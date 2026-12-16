"""Thin wrappers around Polymarket's public HTTP APIs and the CLOB v2 client."""
from __future__ import annotations

import time
from dataclasses import dataclass

import requests

CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"
GEOBLOCK = "https://polymarket.com/api/geoblock"   # Polymarket's own "can this location trade?" check
CHAIN_ID = 137

_session = requests.Session()
_session.headers["User-Agent"] = "poly-rewards-bot/0.1"


def _get(url: str, params: dict | None = None, tries: int = 4):
    last = None
    for i in range(tries):
        try:
            r = _session.get(url, params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:  # network blip
            last = str(e)
        time.sleep(1 + i)
    raise RuntimeError(f"GET {url} failed: {last}")


@dataclass
class MarketInfo:
    condition_id: str
    slug: str
    question: str
    yes_token: str
    no_token: str
    tick: float
    min_order: float
    min_size: float          # rewards min size
    max_spread: float        # rewards max spread, cents
    daily_rate: float        # rewards $/day
    accepting_orders: bool
    end_date_iso: str | None
    protocol: str = "v1"     # "v2": a Polymarket Protocol V2 market, ordered by position id (Exchange V3)


def market_info(condition_id: str) -> MarketInfo:
    m = _get(f"{CLOB}/markets/{condition_id}")
    toks = {t["outcome"].upper(): t["token_id"] for t in m["tokens"]}
    rw = m.get("rewards") or {}
    rate = sum(float(r.get("rewards_daily_rate") or 0) for r in rw.get("rates") or [])
    return MarketInfo(
        condition_id=condition_id,
        slug=m.get("market_slug", ""),
        question=m.get("question", ""),
        yes_token=toks["YES"],
        no_token=toks["NO"],
        tick=float(m.get("minimum_tick_size") or 0.01),
        min_order=float(m.get("minimum_order_size") or 5),
        min_size=float(rw.get("min_size") or 0),
        max_spread=float(rw.get("max_spread") or 0),
        daily_rate=rate,
        accepting_orders=bool(m.get("accepting_orders")) and not m.get("closed"),
        end_date_iso=m.get("end_date_iso"),
        protocol=str(m.get("version") or "v1").lower(),
    )


def geoblock() -> dict:
    """Polymarket's location check: {"blocked": bool, "country": "BR", "region": ..., "ip": ...}.
    Orders from a blocked location are rejected by Polymarket, so live mode refuses to start there."""
    r = _session.get(GEOBLOCK, timeout=15)
    r.raise_for_status()
    d = r.json()
    if not isinstance(d, dict) or not isinstance(d.get("blocked"), bool):
        raise RuntimeError(f"unexpected answer from {GEOBLOCK}")
    return d


def order_book(token_id: str) -> dict:
    return _get(f"{CLOB}/book", {"token_id": token_id})


def order_books(token_ids: list[str]) -> dict[str, dict]:
    """Several order books in one request (POST /books), keyed by token id. Used by the fast check."""
    out: dict[str, dict] = {}
    for i in range(0, len(token_ids), 50):
        chunk = token_ids[i:i + 50]
        r = _session.post(f"{CLOB}/books", json=[{"token_id": t} for t in chunk], timeout=10)
        if r.status_code != 200:
            raise RuntimeError(f"POST /books failed: HTTP {r.status_code}: {r.text[:200]}")
        for b in r.json() or []:
            out[str(b.get("asset_id"))] = b
    return out


def positions(wallet: str) -> dict[str, float]:
    """token_id -> shares held (open positions only)."""
    return positions_detail(wallet)[0]


def positions_detail(wallet: str) -> tuple[dict[str, float], dict[str, float]]:
    """(token_id -> shares held, token_id -> average buy price)."""
    out: dict[str, float] = {}
    avg: dict[str, float] = {}
    cursor = None
    while True:
        p = {"user": wallet, "limit": 500}
        if cursor:
            p["cursor"] = cursor
        d = _get(f"{DATA}/v2/positions", p)
        for x in d.get("data", []):
            out[x["token_id"]] = out.get(x["token_id"], 0.0) + float(x.get("current_size") or 0)
            if float(x.get("avg_price") or 0) > 0:
                avg[x["token_id"]] = float(x["avg_price"])
        pg = d.get("pagination") or {}
        if not pg.get("has_more"):
            return out, avg
        cursor = pg.get("next_cursor")


def wallet_positions(wallet: str) -> list[dict]:
    """Every open position of the wallet: {token_id, condition_id, size, value, price, outcome,
    slug, redeemable}, from Polymarket's data API (it can lag a fill by a minute or so)."""
    rows, cursor = [], None
    while True:
        p = {"user": wallet, "limit": 500}
        if cursor:
            p["cursor"] = cursor
        d = _get(f"{DATA}/v2/positions", p)
        for x in d.get("data", []):
            size = float(x.get("current_size") or 0)
            if size <= 0:
                continue
            rows.append({"token_id": x["token_id"], "condition_id": x.get("condition_id", ""),
                         "size": size, "value": float(x.get("current_value") or 0),
                         "price": float(x.get("current_price") or 0),
                         "avg": float(x.get("avg_price") or 0),
                         "outcome": x.get("outcome", ""), "slug": x.get("slug", ""),
                         "redeemable": bool(x.get("redeemable"))})
        pg = d.get("pagination") or {}
        if not pg.get("has_more"):
            return rows
        cursor = pg.get("next_cursor")


def _pool(m: dict) -> float:
    return sum(float(c.get("rate_per_day") or 0) for c in m.get("rewards_config") or [])


def rewards_markets(pages: int = 4, min_rate: float | None = None) -> list[dict]:
    """Rewarded markets, highest daily rate first. With `min_rate`, keeps reading pages (up to `pages`)
    until a page ends under that pool (v1.52: Dec 9, 2,350 markets had a $10+/day pool; reading only
    the top 1,000 missed 1,350 of them)."""
    out, cur = [], None
    for _ in range(pages):
        p = {"page_size": 500, "order_by": "rate_per_day", "position": "DESC"}
        if cur:
            p["next_cursor"] = cur
        d = _get(f"{CLOB}/rewards/markets/multi", p)
        out += d.get("data", [])
        cur = d.get("next_cursor")
        if not cur or cur == "LTE=" or not d.get("data"):
            break
        if min_rate is not None and _pool(d["data"][-1]) < min_rate:
            break
    return out


def make_client(cfg):
    """Authenticated CLOB v2 client. Imported lazily so dry runs need no keys."""
    from py_clob_client_v2 import ApiCreds, ClobClient

    creds = None
    if cfg.api_key and cfg.api_secret and cfg.api_passphrase:
        creds = ApiCreds(api_key=cfg.api_key, api_secret=cfg.api_secret, api_passphrase=cfg.api_passphrase)
    if int(cfg.signature_type) == 3:              # deposit wallet: lets the bot check signatures
        from . import wallet
        wallet.install_hooks()
    client = ClobClient(CLOB, chain_id=CHAIN_ID, key=cfg.private_key, creds=creds,
                        signature_type=cfg.signature_type, funder=cfg.funder or None)
    if creds is None:
        # v1.59: an existing key is the usual case: derive it first (create_or_derive asked to
        # create a new one first, which fails with a 400 for every start after the first)
        got = None
        try:
            got = client.derive_api_key()
        except Exception:
            got = None
        if got is None or not getattr(got, "api_key", None):
            got = client.create_or_derive_api_key()
        client.set_api_creds(got)
    return client


def recent_trades(condition_id: str, since: float, max_pages: int = 10) -> list[dict]:
    """Taker trades in a market with timestamp >= since (newest first from the API)."""
    out, cur = [], None
    for _ in range(max_pages):
        p = {"condition": condition_id, "limit": 500}
        if cur:
            p["cursor"] = cur
        d = _get(f"{DATA}/v2/trades", p)
        rows = d.get("data", [])
        out += [t for t in rows if t["timestamp"] >= since]
        pg = d.get("pagination") or {}
        if not rows or rows[-1]["timestamp"] < since or not pg.get("has_more"):
            break
        cur = pg.get("next_cursor")
    return out


def price_history(token_id: str, start: float, end: float | None = None) -> list[tuple[float, float]]:
    """(time, price) points of a token's mid from `start`, 1-minute buckets.

    v1.63: Polymarket retired CLOB /prices-history (HTTP 410 since about Dec 11); the data API's
    /v2/prices-history replaces it (token_id / start / end / bucket_seconds, rows {timestamp, price},
    cursor paging). Until this fix the scanner's swing / pump filters let every market through and the
    bot's swing / pump pauses saw nothing for the first hour after a pick."""
    end = end or time.time()
    out, cursor = [], None
    for _ in range(5):
        params = {"token_id": token_id, "start": int(start), "end": int(end), "bucket_seconds": 60}
        if cursor:
            params["cursor"] = cursor
        d = _get(f"{DATA}/v2/prices-history", params, tries=2) or {}
        rows = d.get("data") if isinstance(d, dict) else d
        for p in rows or []:
            t, v = p.get("timestamp", p.get("t")), p.get("price", p.get("p"))
            if t is not None and v is not None:
                out.append((float(t), float(v)))
        pg = (d.get("pagination") if isinstance(d, dict) else None) or {}
        cursor = pg.get("next_cursor")
        if not rows or not pg.get("has_more") or not cursor:
            break
    out.sort()
    return out


def pump(points, now: float | None = None, window_s: float = 3600, min_move: float = 0.03) -> tuple:
    """(token, rise) of the biggest jump over the last `window_s`: how far the latest price is above the
    lowest one seen, as a share of that low, for YES (the price) and NO (1 - price). Moves under
    `min_move` count as 0. ("", 0.0) with fewer than 2 points."""
    now = now or time.time()
    ps = [p for t, p in points if t >= now - window_s]
    if len(ps) < 2:
        return "", 0.0
    cur, lo, hi = ps[-1], min(ps), max(ps)
    yes = (cur - lo) / lo if lo > 0 and cur - lo >= min_move - 1e-9 else 0.0
    no = (hi - cur) / (1 - hi) if hi < 1 and hi - cur >= min_move - 1e-9 else 0.0
    return ("YES", round(yes, 4)) if yes >= no else ("NO", round(no, 4))


def swing(points, now: float | None = None, window_s: float = 3600) -> float:
    """High minus low of the prices seen in the last `window_s` seconds (0 with fewer than 2)."""
    now = now or time.time()
    ps = [p for t, p in points if t >= now - window_s]
    return round(max(ps) - min(ps), 4) if len(ps) >= 2 else 0.0
