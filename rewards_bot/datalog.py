"""v1.57: data for analysing fills and markets later, kept for good in <live>/data/ (next to
transfers.csv; a session reset does not move it):

- fills.csv: one row per fill with its context (book, spread, depth, queue at our price, the taker's
  size, the scanner's view of the market, any pause on).
- markouts.csv: what happened after each fill, one row per measure ("long" format, so new measures
  need no new columns): the token's mid at +1/5/15/30/60 min and +6 h, and the taker's wallet.
- markets_daily/<UTC date>.csv: per market and day, seconds quoted two-sided / one-sided /
  sell-only / paused (by reason), average order size and distance from the mid, est. rewards, fills.
- scans/<UTC date>.csv: the top 50 candidates of a scan whenever the picks change, and at least
  every 10 minutes (est. $/day, score, sells/day, expected loss, picked or why not). Past days are
  gzipped.

Everything here only writes files; a failure to write never stops the bot.
"""
from __future__ import annotations

import csv
import datetime as dt
import gzip
import json
import os
import shutil
import threading
import time
from pathlib import Path

MARKOUTS_MIN = (1, 5, 15, 30, 60, 360)
FLUSH_S = 600.0          # markets_daily is rewritten this often (and at shutdown)
SCAN_EVERY_S = 600.0     # a scan is written at least this often, and on every change of picks
SCAN_ROWS = 50

FILL_COLS = ["fill_id", "ts", "utc", "market", "cid", "token", "side", "size", "price", "held_after",
             "mid", "best_bid", "best_ask", "spread", "token_bid", "token_ask",
             "bid_depth_2c", "ask_depth_2c", "bid_depth_5c", "ask_depth_5c", "level_at_price",
             "taker_size", "taker_price", "pause",
             "scan_est_day", "scan_score_day", "scan_share", "scan_sells_day", "scan_exp_loss_day",
             "scan_pool_day", "scan_age_h", "scan_volume_24h", "picked_min_ago"]
SCAN_COLS = ["ts", "rank", "slug", "cid", "picked", "est_day", "score_day", "exp_loss_day", "sells_day",
             "share", "cost", "pool_day", "min_size", "mid", "spread", "age_h", "volume_24h", "skip"]
DAY_COLS = ["day", "market", "secs_two_sided", "secs_one_sided", "secs_sell_only", "secs_paused",
            "pause_reasons", "avg_order_shares", "avg_dist_c", "est_rewards", "fills", "buys",
            # v1.59: market sells (5+ shares, live feed) on a token while our bid rested on it, and
            # buys of the other token at the same time (they can match our bid too); order-seconds
            # our orders rested, and of those, seconds Polymarket said they were scoring
            "mkt_sells_while_bid", "mkt_opp_buys_while_bid", "order_secs_resting", "order_secs_scoring",
            # v1.61: the fill-risk rule's predicted $ lost to fills (compare with fill_outcomes.csv),
            # and seconds a bid was pulled by it
            "pred_fill_loss", "fill_risk_skip_secs"]
OUTCOME_COLS = ["fill_id", "market", "token", "bought_utc", "shares", "buy_price", "ended", "ended_utc",
                "exit_price", "minutes_held", "pnl"]
SCORING_COLS = ["ts", "utc", "market", "order_id", "side", "token", "price", "size", "scoring"]


def _utc_day(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")


def book_context(book, token: str, price: float | None) -> dict:
    """Spread, depth within 2c / 5c of the mid on both sides, and the shares resting at our fill
    price on our side, from the YES book (a NO price p sits at 1 - p on the YES book)."""
    out = {}
    if book is None or book.mid is None:
        return out
    mid = book.mid
    out.update(mid=round(mid, 4), best_bid=book.best_bid, best_ask=book.best_ask,
               spread=round(book.best_ask - book.best_bid, 4) if book.best_ask is not None
               and book.best_bid is not None else None)
    if token == "YES":
        out.update(token_bid=book.best_bid, token_ask=book.best_ask)
    else:
        out.update(token_bid=None if book.best_ask is None else round(1 - book.best_ask, 4),
                   token_ask=None if book.best_bid is None else round(1 - book.best_bid, 4))
    for c in (2, 5):
        w = c / 100 + 1e-9
        out[f"bid_depth_{c}c"] = round(sum(p * s for p, s in book.bids if mid - p <= w), 2)
        out[f"ask_depth_{c}c"] = round(sum(p * s for p, s in book.asks if p - mid <= w), 2)
    if price is not None:
        yes_px = price if token == "YES" else 1 - price
        levels = book.bids if token == "YES" else book.asks
        out["level_at_price"] = round(sum(s for p, s in levels if abs(p - yes_px) < 1e-6), 2)
    return out


class DataLog:
    def __init__(self, folder):
        self.dir = Path(folder)
        self.lock = threading.Lock()
        self.pending: list[tuple] = []          # (due, fill_id, minutes, cid, token)
        self.days: dict[tuple, dict] = {}       # (day, slug) -> totals for markets_daily
        self.last_flush = time.time()
        self.last_scan = 0.0
        self.last_picks: tuple = ()
        self.n = 0
        self.scoring_state: dict[str, bool] = {}   # order id -> last scoring answer (log changes only)
        self._load_pending()
        self.lots: dict[str, list] = self._load_json("open_lots.json", {})   # "cid|token" -> [[fid, ts, shares, price]]

    # ----- files -----
    def _append(self, name: str, cols: list[str], row: dict):
        try:
            path = self.dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists()
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError:
            pass

    def _load_json(self, name, default):
        try:
            return json.loads((self.dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save_json(self, name, data):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = (self.dir / name).with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.dir / name)
        except OSError:
            pass

    def _pending_path(self):
        return self.dir / "markouts_pending.json"

    def _load_pending(self):
        try:
            self.pending = [tuple(x) for x in json.loads(self._pending_path().read_text(encoding="utf-8"))]
        except (OSError, ValueError):
            self.pending = []

    def _save_pending(self):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self._pending_path().with_suffix(".tmp")
            tmp.write_text(json.dumps(self.pending), encoding="utf-8")
            os.replace(tmp, self._pending_path())
        except OSError:
            pass

    # ----- fills -----
    def fill(self, info, token: str, side: str, size: float, price, held: float, book=None,
             taker=None, pause=None, scan=None, picked_at=None, now=None, how: str = "") -> str:
        now = now or time.time()
        self.n += 1
        fid = f"{int(now * 1000)}-{self.n}"
        row = {"fill_id": fid, "ts": round(now, 3), "utc": dt.datetime.fromtimestamp(now, dt.timezone.utc)
               .strftime("%Y-%m-%d %H:%M:%S"), "market": info.slug, "cid": info.condition_id, "token": token,
               "side": side, "size": size, "price": price, "held_after": held, "pause": pause or ""}
        row.update(book_context(book, token, price))
        if taker:
            row.update(taker_size=taker.get("taker_size"), taker_price=taker.get("taker_price"))
        for k in ("est_day", "score_day", "share", "sells_day", "exp_loss_day", "pool_day", "age_h", "volume_24h"):
            if scan and scan.get(k) is not None:
                row[f"scan_{k}"] = scan.get(k)
        if picked_at:
            row["picked_min_ago"] = round((now - picked_at) / 60, 1)
        self._append("fills.csv", FILL_COLS, row)
        with self.lock:
            for m in MARKOUTS_MIN:
                self.pending.append((now + m * 60, fid, m, info.condition_id, token))
            self.pending.append((now + 90, fid, "taker", info.condition_id, token, price, size))
            self._save_pending()
            d = self.days.setdefault((_utc_day(now), info.slug), self._new_day())
            d["fills"] += 1
            d["buys"] += side == "BUY"
        self._outcome(info.slug, f"{info.condition_id}|{token}", token, fid, side, size, price, now, how)
        return fid

    def _outcome(self, slug, key, token, fid, side, size, price, now, how):
        """v1.59: how each bought lot ended (fill_outcomes.csv), first in first out per token: the
        sell's kind (exit sell / hedge / position stop / kill switch / by hand), price, time held, P&L.
        Lots still held stay in open_lots.json (kept across restarts)."""
        utc = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            lots = self.lots.setdefault(key, [])
            if side == "BUY":
                lots.append([fid, now, float(size), price])
            else:
                left = float(size)
                while left > 1e-6 and lots:
                    lot = lots[0]
                    take = min(left, lot[2])
                    pnl = round(take * (price - lot[3]), 4) if price is not None and lot[3] is not None else ""
                    self._append("fill_outcomes.csv", OUTCOME_COLS, {
                        "fill_id": lot[0], "market": slug, "token": token, "bought_utc": utc(lot[1]),
                        "shares": round(take, 4), "buy_price": lot[3], "ended": how or "exit sell",
                        "ended_utc": utc(now), "exit_price": price,
                        "minutes_held": round((now - lot[1]) / 60, 1), "pnl": pnl})
                    lot[2] -= take
                    left -= take
                    if lot[2] <= 1e-6:
                        lots.pop(0)
            if not lots:
                self.lots.pop(key, None)
            self._save_json("open_lots.json", self.lots)

    def sells_seen(self, slug: str, sells: int, opp_buys: int, now=None):
        """v1.59: market sells (and other-token buys) that came while our bid rested: fill share =
        our buy fills / these."""
        if not sells and not opp_buys:
            return
        now = now or time.time()
        with self.lock:
            d = self.days.setdefault((_utc_day(now), slug), self._new_day())
            d["mkt_sells"] += sells
            d["mkt_opp"] += opp_buys

    def scoring(self, rows, secs: float, now=None):
        """v1.59: Polymarket's answer to "is this order earning rewards" for our resting orders.
        rows: [(slug, order_id, side, token, price, size, scoring)], asked every `secs` seconds.
        Adds order-seconds resting / scoring to markets_daily; orders_scoring.csv gets a row when an
        order is first seen and whenever its answer changes."""
        now = now or time.time()
        secs = max(0.0, min(secs, 600.0))
        utc = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            for slug, oid, side, token, price, size, ok in rows:
                d = self.days.setdefault((_utc_day(now), slug), self._new_day())
                d["rest"] += secs
                d["score"] += secs if ok else 0.0
        for slug, oid, side, token, price, size, ok in rows:
            if self.scoring_state.get(oid) != bool(ok):
                self.scoring_state[oid] = bool(ok)
                self._append("orders_scoring.csv", SCORING_COLS, {
                    "ts": round(now, 1), "utc": utc, "market": slug, "order_id": oid, "side": side,
                    "token": token, "price": price, "size": size, "scoring": int(bool(ok))})
        live = {r[1] for r in rows}
        self.scoring_state = {k: v for k, v in self.scoring_state.items() if k in live}

    def markouts(self, price_of, taker_of=None, now=None):
        """Measure what is due: price_of(cid, token) -> the token's mid now (or None: tried again
        next cycle, given up after 10 min); taker_of(cid, fill_id, token, price, size) -> the
        taker's wallet."""
        now = now or time.time()
        with self.lock:
            due = [p for p in self.pending if p[0] <= now]
        if not due:
            return
        done = []
        for p in due:
            due_t, fid, what, cid, token = p[:5]
            val = None
            try:
                if what == "taker":
                    val = taker_of(cid, fid, token, *(list(p[5:7]) + [None, None])[:2]) if taker_of else ""
                else:
                    val = price_of(cid, token)
            except Exception:
                val = None
            if val is None and now - due_t < 600:
                continue
            self._append("markouts.csv", ["fill_id", "measured_at", "what", "value"],
                         {"fill_id": fid, "measured_at": round(now, 1),
                          "what": "taker_wallet" if what == "taker" else f"mid_{what}m",
                          "value": "" if val is None else val})
            done.append(p)
        with self.lock:
            self.pending = [p for p in self.pending if p not in done]   # (tuples from JSON are lists)
            self._save_pending()

    # ----- markets per day -----
    @staticmethod
    def _new_day():
        return {"two": 0.0, "one": 0.0, "sell": 0.0, "paused": 0.0, "reasons": {}, "size_t": 0.0,
                "dist_t": 0.0, "q_t": 0.0, "est": 0.0, "fills": 0, "buys": 0,
                "mkt_sells": 0, "mkt_opp": 0, "rest": 0.0, "score": 0.0, "pred": 0.0, "skip": 0.0}

    def market_tick(self, slug: str, secs: float, state: str, reason: str = "", est_day: float = 0.0,
                    size: float | None = None, dist_c: float | None = None, now=None,
                    pred_loss_day: float = 0.0, risk_skip: bool = False):
        """Count `secs` of one market's time in `state` (two / one / sell / paused)."""
        if secs <= 0 or secs > 600:
            return
        now = now or time.time()
        with self.lock:
            d = self.days.setdefault((_utc_day(now), slug), self._new_day())
            d[state] = d.get(state, 0.0) + secs
            if state == "paused" and reason:
                d["reasons"][reason] = d["reasons"].get(reason, 0.0) + secs
            if size is not None and dist_c is not None:
                d["size_t"] += size * secs
                d["dist_t"] += dist_c * secs
                d["q_t"] += secs
            d["est"] += est_day * secs / 86400
            d["pred"] = d.get("pred", 0.0) + pred_loss_day * secs / 86400
            if risk_skip:
                d["skip"] = d.get("skip", 0.0) + secs
        if now - self.last_flush > FLUSH_S:
            self.flush(now)

    def flush(self, now=None):
        now = now or time.time()
        self.last_flush = now
        with self.lock:                           # take what was counted; new ticks start afresh
            days, self.days = self.days, {}
        by_day: dict[str, list] = {}
        for (day, slug), d in days.items():
            by_day.setdefault(day, []).append((slug, d))
        for day, rows in by_day.items():
            path = self.dir / "markets_daily" / f"{day}.csv"
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                old = {}
                if path.exists():
                    with open(path, encoding="utf-8") as f:
                        old = {r["market"]: r for r in csv.DictReader(f)}
                for slug, d in rows:
                    old[slug] = self._day_row(day, slug, d, old.get(slug))
                tmp = path.with_suffix(".tmp")
                with open(tmp, "w", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=DAY_COLS)
                    w.writeheader()
                    for r in sorted(old.values(), key=lambda r: r["market"]):
                        w.writerow(r)
                os.replace(tmp, path)
            except OSError:
                continue

    @staticmethod
    def _day_row(day, slug, d, old=None):
        """A markets_daily row: this run's totals added to what an earlier run wrote that day."""
        def f(k):
            try:
                return float((old or {}).get(k) or 0)
            except ValueError:
                return 0.0
        q_old = f("secs_two_sided") + f("secs_one_sided")
        q_new = d["q_t"]
        size = ((f("avg_order_shares") * q_old + d["size_t"]) / (q_old + q_new)) if q_old + q_new else 0.0
        dist = ((f("avg_dist_c") * q_old + d["dist_t"]) / (q_old + q_new)) if q_old + q_new else 0.0
        reasons = {}
        try:
            reasons = json.loads((old or {}).get("pause_reasons") or "{}")
        except ValueError:
            pass
        for k, v in d["reasons"].items():
            reasons[k] = round(reasons.get(k, 0.0) + v)
        return {"day": day, "market": slug,
                "secs_two_sided": round(f("secs_two_sided") + d["two"]),
                "secs_one_sided": round(f("secs_one_sided") + d["one"]),
                "secs_sell_only": round(f("secs_sell_only") + d["sell"]),
                "secs_paused": round(f("secs_paused") + d["paused"]),
                "pause_reasons": json.dumps(reasons, sort_keys=True),
                "avg_order_shares": round(size, 2), "avg_dist_c": round(dist, 2),
                "est_rewards": round(f("est_rewards") + d["est"], 4),
                "fills": int(f("fills") + d["fills"]), "buys": int(f("buys") + d["buys"]),
                "mkt_sells_while_bid": int(f("mkt_sells_while_bid") + d.get("mkt_sells", 0)),
                "mkt_opp_buys_while_bid": int(f("mkt_opp_buys_while_bid") + d.get("mkt_opp", 0)),
                "order_secs_resting": round(f("order_secs_resting") + d.get("rest", 0.0)),
                "order_secs_scoring": round(f("order_secs_scoring") + d.get("score", 0.0)),
                "pred_fill_loss": round(f("pred_fill_loss") + d.get("pred", 0.0), 4),
                "fill_risk_skip_secs": round(f("fill_risk_skip_secs") + d.get("skip", 0.0))}

    # ----- scans -----
    def scan(self, result: dict, now=None):
        now = now or time.time()
        picks = tuple(sorted(result.get("picks") or []))
        if picks == self.last_picks and now - self.last_scan < SCAN_EVERY_S:
            return
        self.last_picks, self.last_scan = picks, now
        rows = (result.get("candidates") or []) + (result.get("too_big") or [])
        day = _utc_day(now)
        name = f"scans/{day}.csv"
        if not (self.dir / name).exists():
            self._tidy_scans(day)
        for i, r in enumerate(rows[:SCAN_ROWS]):
            self._append(name, SCAN_COLS, {
                "ts": round(now, 1), "rank": i + 1, "slug": r.get("slug"), "cid": r.get("condition_id"),
                "picked": int(bool(r.get("picked"))), "est_day": r.get("est_day"),
                "score_day": r.get("score_day"), "exp_loss_day": r.get("exp_loss_day"),
                "sells_day": r.get("sells_day"), "share": r.get("share"), "cost": r.get("cost"),
                "pool_day": r.get("pool_day"), "min_size": r.get("min_size"), "mid": r.get("mid"),
                "spread": r.get("spread"), "age_h": r.get("age_h"), "volume_24h": r.get("volume_24h"),
                "skip": r.get("skip") or ""})

    def _tidy_scans(self, today: str):
        for f in (self.dir / "scans").glob("*.csv") if (self.dir / "scans").exists() else []:
            if f.stem < today:
                try:
                    with open(f, "rb") as src, gzip.open(f.with_suffix(".csv.gz"), "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    f.unlink()
                except OSError:
                    pass
