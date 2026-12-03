"""Paper trading: virtual orders filled against Polymarket's real trade tape, plus estimated rewards.

Fill rule (conservative on queue position): a resting order fills only when a real taker trade goes
*through* its price, i.e. our BUY of token T at p fills on a taker SELL of T below p, or a taker BUY of
the complement above 1 - p (Yes and No books are mirrors). Fills happen at our price, maker fee 0.
Held Yes + No pairs are merged back into $1 each, as you would on the website.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from . import polymarket as pm

EPS = 1e-9
CANCEL_GRACE_S = 600   # keep cancelled orders this long so late-reported trades can still fill them


class PaperBroker:
    def __init__(self, state_dir: Path, bankroll: float):
        self.path = state_dir / "paper.json"
        if self.path.exists():
            self.s = json.loads(self.path.read_text())
        else:
            self.s = {"started": time.time(), "start_cash": bankroll, "cash": bankroll, "positions": {},
                      "orders": {}, "last_trade_ts": {}, "rewards": {}, "fills": [], "seen": {}}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s))
        tmp.replace(self.path)

    # ----- broker interface used by the bot -----
    def cash(self) -> float:
        return self.s["cash"]

    def positions(self) -> dict[str, float]:
        return dict(self.s["positions"])

    def open_orders(self, condition_id: str, at: float | None = None) -> list[dict]:
        """Orders live at time `at` (default now). A cancelled order stays on file for a while, so a trade
        that happened before the cancel but shows up in the trade feed later still fills it, as it would
        have on the real exchange."""
        now = time.time()
        at = now if at is None else at
        for oid in [i for i, o in self.s["orders"].items()
                    if 0 < float(o.get("expiration") or 0) <= at
                    or now - float(o.get("cancelled_at") or now) > CANCEL_GRACE_S]:
            self.s["orders"].pop(oid)
        return [o for o in self.s["orders"].values() if o["market"] == condition_id
                and not 0 < float(o.get("cancelled_at") or 0) <= at]

    def cancel(self, ids: list[str]):
        now = time.time()
        for i in ids:
            o = self.s["orders"].get(i)
            if o is not None and not o.get("cancelled_at"):
                o["cancelled_at"] = now

    def cancel_all(self):
        self.cancel(list(self.s["orders"]))

    def post(self, condition_id: str, token_id: str, side: str, price: float, size: float,
             expiration: int = 0) -> str:
        oid = uuid.uuid4().hex[:12]
        self.s["orders"][oid] = {"id": oid, "market": condition_id, "asset_id": token_id, "side": side,
                                 "price": str(price), "original_size": str(size), "size_matched": "0",
                                 "created": time.time(), "expiration": str(expiration)}
        return oid

    def entry_prices(self, infos: dict) -> dict[str, float]:
        """token_id -> average buy price of the shares still held, replayed from the fill log."""
        tok = {}
        for info in infos.values():
            tok[(info.slug, "YES")] = info.yes_token
            tok[(info.slug, "NO")] = info.no_token
        qty: dict[str, float] = {}
        avg: dict[str, float] = {}
        for f in self.s["fills"]:
            t = tok.get((f["market"], f["token"]))
            if t is None:
                continue
            q = float(f["size"])
            if f["side"] == "BUY":
                old = max(qty.get(t, 0.0), 0.0)
                avg[t] = (avg.get(t, 0.0) * old + f["price"] * q) / (old + q) if old + q > EPS else f["price"]
                qty[t] = old + q
            else:
                qty[t] = qty.get(t, 0.0) - q
        return {t: p for t, p in avg.items() if self.s["positions"].get(t, 0.0) > EPS}

    def accrue_reward(self, condition_id: str, amount: float):
        self.s["rewards"][condition_id] = self.s["rewards"].get(condition_id, 0.0) + amount

    # ----- fills -----
    def match(self, info: pm.MarketInfo, log=None):
        cid = info.condition_id
        last = self.s["last_trade_ts"].get(cid)
        trades = pm.recent_trades(cid, since=last if last is not None else time.time())
        if last is None:
            self.s["last_trade_ts"][cid] = int(time.time())
            return
        seen = set(self.s["seen"].get(cid, []))
        comp = {info.yes_token: info.no_token, info.no_token: info.yes_token}
        newest = last
        for t in sorted(trades, key=lambda x: x["timestamp"]):
            key = f'{t["transaction_hash"]}:{t["token_id"]}:{t["side"]}:{t["price"]}:{t["size"]}'
            if t["timestamp"] < last or key in seen:
                continue
            seen.add(key)
            newest = max(newest, t["timestamp"])
            left = float(t["size"])
            for o in sorted(self.open_orders(cid, at=t["timestamp"]), key=lambda o: o["created"]):
                if left <= EPS or t["timestamp"] < o["created"]:
                    continue
                p = float(o["price"])
                tp = float(t["price"])
                same = t["token_id"] == o["asset_id"]
                other = t["token_id"] == comp.get(o["asset_id"])
                if o["side"] == "BUY":
                    hit = (same and t["side"] == "SELL" and tp < p - EPS) or \
                          (other and t["side"] == "BUY" and tp > 1 - p + EPS)
                else:
                    hit = (same and t["side"] == "BUY" and tp > p + EPS) or \
                          (other and t["side"] == "SELL" and tp < 1 - p - EPS)
                if not hit:
                    continue
                rem = float(o["original_size"]) - float(o["size_matched"])
                q = min(rem, left)
                if q <= EPS:
                    continue
                left -= q
                o["size_matched"] = str(float(o["size_matched"]) + q)
                pos = self.s["positions"]
                if o["side"] == "BUY":
                    self.s["cash"] -= q * p
                    pos[o["asset_id"]] = pos.get(o["asset_id"], 0.0) + q
                else:
                    self.s["cash"] += q * p
                    pos[o["asset_id"]] = pos.get(o["asset_id"], 0.0) - q
                fill = {"ts": t["timestamp"], "market": info.slug, "token": "YES" if o["asset_id"] == info.yes_token
                        else "NO", "side": o["side"], "price": p, "size": round(q, 4)}
                self.s["fills"].append(fill)
                if log:
                    log.event("paper_fill", **fill)
                if float(o["size_matched"]) >= float(o["original_size"]) - EPS:
                    self.s["orders"].pop(o["id"], None)
        self.s["last_trade_ts"][cid] = newest
        self.s["seen"][cid] = list(seen)[-2000:]
        self._merge(info, log)

    def market_sell(self, info: pm.MarketInfo, token_id: str, size: float, price: float, log=None):
        """Sell held shares at once at `price` (the best bid now), e.g. for a position stop-loss."""
        q = min(size, self.s["positions"].get(token_id, 0.0))
        if q <= EPS:
            return
        self.s["positions"][token_id] -= q
        self.s["cash"] += q * price
        fill = {"ts": int(time.time()), "market": info.slug,
                "token": "YES" if token_id == info.yes_token else "NO", "side": "SELL",
                "price": round(price, 4), "size": round(q, 4)}
        self.s["fills"].append(fill)
        if log:
            log.event("paper_fill", **fill)

    def _merge(self, info: pm.MarketInfo, log=None):
        pos = self.s["positions"]
        m = min(pos.get(info.yes_token, 0.0), pos.get(info.no_token, 0.0))
        if m > EPS:
            pos[info.yes_token] -= m
            pos[info.no_token] -= m
            self.s["cash"] += m
            if log:
                log.event("paper_merge", market=info.slug, pairs=round(m, 4))

    # ----- report -----
    def report(self, infos: dict, mids: dict) -> dict:
        pos = self.s["positions"]
        marked = 0.0
        for cid, info in infos.items():
            mid = mids.get(cid)
            if mid is not None:
                marked += pos.get(info.yes_token, 0) * mid + pos.get(info.no_token, 0) * (1 - mid)
        trading = self.s["cash"] + marked - self.s["start_cash"]
        rewards = sum(self.s["rewards"].values())
        days = (time.time() - self.s["started"]) / 86400
        by_mkt = {}
        for f in self.s["fills"]:
            d = by_mkt.setdefault(f["market"], {"fills": 0, "notional": 0.0})
            d["fills"] += 1
            d["notional"] += f["price"] * f["size"]
        return {"days": round(days, 2), "fills": len(self.s["fills"]), "fills_by_market": by_mkt,
                "cash": round(self.s["cash"], 2), "positions_marked": round(marked, 2),
                "trading_pnl": round(trading, 2), "est_rewards": round(rewards, 2),
                "rewards_by_market": {infos[c].slug if c in infos else c: round(v, 2)
                                      for c, v in self.s["rewards"].items()},
                "total_pnl": round(trading + rewards, 2),
                "total_pnl_if_rewards_25pct": round(trading + 0.25 * rewards, 2)}
