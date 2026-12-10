"""Pure quoting logic for the liquidity-rewards bot. No network calls here, so it is easy to test.

All prices are in "Yes terms" unless noted. Polymarket's Yes and No books are mirrors:
a No bid at q is the same as a Yes ask at 1 - q.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

EPS = 1e-9


@dataclass
class Book:
    bids: list[tuple[float, float]]  # (price, size), best first
    asks: list[tuple[float, float]]  # (price, size), best first

    @classmethod
    def from_raw(cls, raw: dict) -> "Book":
        bids = sorted(((float(b["price"]), float(b["size"])) for b in raw.get("bids", [])), reverse=True)
        asks = sorted((float(a["price"]), float(a["size"])) for a in raw.get("asks", []))
        return cls(bids=bids, asks=asks)

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2


def exit_depth(book: Book, token: str, within: float = 0.02) -> float:
    """Dollars of bids within `within` of the best bid for a token: what we could sell into
    without moving the price more than that. YES bids are the book's bids; NO bids are the YES
    asks (a NO bid at 1 - ask)."""
    if token == "YES":
        if not book.bids:
            return 0.0
        top = book.bids[0][0]
        return sum(p * s for p, s in book.bids if top - p <= within + 1e-9)
    if not book.asks:
        return 0.0
    top = book.asks[0][0]
    return sum((1 - p) * s for p, s in book.asks if p - top <= within + 1e-9)


def walk_price(book: Book, token: str, size: float, floor: float = 0.0) -> tuple[float, float] | None:
    """Average price a market sell of `size` shares of `token` would get, walking the bids from the
    best down (YES bids are the book's bids, NO bids are 1 - the YES asks), and the shares the book
    takes at `floor` or better. Shares the book can't take are counted at its lowest bid, so a thin
    book reads as a deep drop. None when there are no bids. (v1.49: Dec 9, 57 Russian warhead shares
    at a 0.15 best bid averaged 0.1175 when swept.)"""
    levels = book.bids if token == "YES" else [(round(1 - p, 6), s) for p, s in book.asks]
    if not levels or size <= 0:
        return None
    left, usd, taken = size, 0.0, 0.0
    for p, s in levels:
        q = min(left, s)
        usd += p * q
        if p >= floor - 1e-9:
            taken += q
        left -= q
        if left <= 1e-9:
            break
    if left > 1e-9:
        usd += levels[-1][0] * left
    return usd / size, taken


def level_sizes(book: Book, token: str, price: float, tick: float, n: int = 4) -> list[float]:
    """Shares bid for `token` at `price` and at the n-1 ticks under it (token terms; our own resting
    order included when it is on the book). NO bids are the YES asks at 1 - price."""
    out = []
    for k in range(n):
        p = round(price - k * tick, 6)
        if token == "YES":
            out.append(round(sum(s for q, s in book.bids if abs(q - p) < tick / 2), 2))
        else:
            out.append(round(sum(s for q, s in book.asks if abs(q - (1 - p)) < tick / 2), 2))
    return out


@dataclass
class RewardParams:
    min_size: float        # shares per order needed to score
    max_spread: float      # cents from mid
    daily_rate: float      # $ per day for the whole market


@dataclass
class Quote:
    token: str             # "YES" or "NO"
    side: str              # "BUY" or "SELL"
    price: float           # price of that token
    size: float            # shares

    def key(self) -> tuple:
        return (self.token, self.side, round(self.price, 4))


@dataclass
class QuoteSettings:
    back_ticks: int = 0          # 0 = join the best bid, 1 = one tick behind (fewer fills, lower score)
    size_mult: float = 1.0       # order size = min_size * size_mult
    max_market_usd: float = 50.0  # cap on cash committed to buy orders in one market
    max_buy_price: float = 0.90   # never buy a token priced above this
    min_buy_price: float = 0.0    # never buy a token priced below this (0 = off)
    exit_edge: float = 0.01       # sell held shares at no less than (average buy price + this)
    fill_budget: bool = False     # make orders bigger than the minimum to use max_market_usd


def floor_tick(p: float, tick: float) -> float:
    return round(math.floor(p / tick + EPS) * tick, 6)


def ceil_tick(p: float, tick: float) -> float:
    return round(math.ceil(p / tick - EPS) * tick, 6)


def order_score(max_spread_c: float, spread_c: float) -> float:
    """Polymarket's per-order score S = ((v - s) / v)^2, zero outside the max spread."""
    if spread_c >= max_spread_c:
        return 0.0
    return ((max_spread_c - spread_c) / max_spread_c) ** 2


def spend_budget(budget: float, size: int, mid: float, bid: float, ask: float, max_spread_c: float,
                 buy_yes: bool, buy_no: bool):
    """How to spend one market's budget on buy orders: (buy_yes, buy_no, yes_size, no_size), or None
    when no choice scores (then the minimum-size orders are left as they are).

    Only sides whose minimum order fits are considered, so money is never kept for a side that
    can't be bought (a 20-share NO at 88c is $17.60). With both sides affordable it compares:
    YES only, NO only (each scored at 1/3 when the mid is 10-90c, as Polymarket does, and zero
    outside it), and both sides with equal shares (scored by the smaller side)."""
    yes_px, no_px = bid, round(1 - ask, 6)
    s_yes = order_score(max_spread_c, abs(mid - bid) * 100)
    s_no = order_score(max_spread_c, abs(ask - mid) * 100)
    one_sided = 1 / 3 if 0.10 <= mid <= 0.90 else 0.0
    options = []                       # (score, buy_yes, buy_no, yes_size, no_size)
    if buy_yes and size * yes_px <= budget + EPS:
        n = max(size, math.floor(budget / yes_px + EPS))
        options.append((n * s_yes * one_sided, True, False, n, size))
    if buy_no and size * no_px <= budget + EPS:
        n = max(size, math.floor(budget / no_px + EPS))
        options.append((n * s_no * one_sided, False, True, size, n))
    if buy_yes and buy_no and size * (yes_px + no_px) <= budget + EPS:
        n = max(size, math.floor(budget / (yes_px + no_px) + EPS))
        options.append((n * min(s_yes, s_no), True, True, n, n))
    best = max(options, key=lambda o: o[0], default=None)
    if best is None or best[0] <= 0:
        return None
    return best[1:]


def quote_prices(book: Book, params: RewardParams, tick: float, settings: QuoteSettings):
    """(bid, ask) in Yes terms: join the best bid / ask (minus back_ticks), inside the scoring band."""
    mid = book.mid
    v = params.max_spread / 100.0
    bid = floor_tick(book.best_bid - settings.back_ticks * tick, tick)
    lo_band = ceil_tick(mid - v + tick / 2, tick)          # strictly inside max spread
    bid = max(bid, lo_band)
    bid = min(bid, floor_tick(book.best_ask - tick, tick))
    ask = ceil_tick(book.best_ask + settings.back_ticks * tick, tick)
    hi_band = floor_tick(mid + v - tick / 2, tick)
    ask = min(ask, hi_band)
    ask = max(ask, ceil_tick(book.best_bid + tick, tick))
    return bid, ask


def fit_exit_depth(wanted: list, book: Book, mult: float, min_size: float) -> tuple[list, str]:
    """Exit-depth floor: a buy is allowed only while the bids within 2c on its token are worth at
    least `mult` times the order, so a fill can be sold without a big price hit. Too big an order
    is cut down to fit; below the reward minimum it is dropped. (quotes, note); mult 0 = off."""
    if not mult or mult <= 0:
        return wanted, ""
    out, notes = [], []
    for q in wanted:
        if q.side == "BUY" and q.price > 0:
            depth = exit_depth(book, q.token)
            if q.price * q.size > depth / mult + EPS:
                n = math.floor(depth / mult / q.price + EPS)
                if n < min_size:
                    notes.append(f"exit depth ${depth:,.0f} < {mult:g}x a {q.token} order")
                    continue
                notes.append(f"{q.token} cut to {n} shares (exit depth ${depth:,.0f})")
                q = Quote(q.token, q.side, q.price, n)
        out.append(q)
    return out, "; ".join(notes)


def sides_info(book: Book, params: RewardParams, tick: float, yes_pos: float, no_pos: float,
               settings: QuoteSettings, min_order: float, wanted: list) -> tuple[str, str]:
    """Which sides a market is quoted on and why only one, for the panel: ("YES + NO", ""),
    ("YES only", "NO min $17.60 > $4.73"), ... Sell orders on held shares count as a side."""
    if book.mid is None:
        return "-", ""
    buys = {q.token for q in wanted if q.side == "BUY"}
    sells = {q.token for q in wanted if q.side == "SELL"}
    if not buys and not sells:
        return "none", ""
    # Bid side (Yes terms): BUY YES or SELL NO; ask side: BUY NO or SELL YES.
    bid_side = "YES" in buys or "NO" in sells
    ask_side = "NO" in buys or "YES" in sells
    if bid_side and ask_side:
        if not buys:
            return "selling only", "both tokens held"
        return ("YES + NO" if len(buys) == 2 else
                f"{next(iter(buys))} + sell held {next(iter(sells))}"), ""
    if not buys:
        return f"sell held {next(iter(sells))}", ""
    have = next(iter(buys))
    other = "NO" if have == "YES" else "YES"
    bid, ask = quote_prices(book, params, tick, settings)
    px = round(1 - ask, 6) if other == "NO" else bid
    size = max(math.ceil(params.min_size * settings.size_mult), math.ceil(min_order))
    held = yes_pos if other == "YES" else no_pos
    if held > 0.01:
        why = f"{other} already held"
    elif px > settings.max_buy_price + EPS:
        why = f"{other} {px * 100:.0f}c > max buy {settings.max_buy_price * 100:.0f}c"
    elif px < settings.min_buy_price - EPS:
        why = f"{other} {px * 100:.0f}c < min buy {settings.min_buy_price * 100:.0f}c"
    elif size * px > settings.max_market_usd + EPS:
        why = f"{other} min ${size * px:.2f} > ${settings.max_market_usd:.2f}"
    else:
        why = "one side scores more per $"
    return f"{have} only", why


def desired_quotes(book: Book, params: RewardParams, tick: float, yes_pos: float, no_pos: float,
                   settings: QuoteSettings, min_order: float = 5.0,
                   yes_entry: float | None = None, no_entry: float | None = None) -> list[Quote]:
    """Two-sided quotes at the scoring minimum size.

    Bid side (Yes terms): BUY Yes at the best bid, or SELL No inventory there.
    Ask side (Yes terms): BUY No at 1 - best ask, or SELL Yes inventory at the best ask.
    Held inventory is quoted on the side that reduces it, so a fill does not need more cash.
    No buy is quoted above `settings.max_buy_price` or below `settings.min_buy_price` (selling held shares is always allowed).
    Held shares are offered at the market price, but never below their average buy price
    (`yes_entry` / `no_entry`) + `settings.exit_edge`: in a backtest of 4,509 real maker fills, waiting
    for entry + 1c halved the average fill loss compared with selling into a dip.
    """
    mid = book.mid
    if mid is None:
        return []
    size = max(math.ceil(params.min_size * settings.size_mult), math.ceil(min_order))
    bid, ask = quote_prices(book, params, tick, settings)

    quotes: list[Quote] = []
    budget = settings.max_market_usd
    # Never add to a token already held (no averaging down): a market holds at most one
    # minimum-size fill per side, which caps one-leg exposure. Buying the other token is still
    # allowed, since a Yes+No pair is worth $1 and takes risk off.
    buy_yes = yes_pos <= 0.01 and no_pos < min_order and 0 < bid < 1 \
        and settings.min_buy_price - EPS <= bid <= settings.max_buy_price + EPS
    buy_no = no_pos <= 0.01 and yes_pos < min_order and 0 < ask < 1 \
        and settings.min_buy_price - EPS <= 1 - ask <= settings.max_buy_price + EPS
    yes_size = no_size = size
    if settings.fill_budget and (buy_yes or buy_no):
        # Spend this market's whole budget on the buys that score best per dollar.
        pick = spend_budget(budget, size, mid, bid, ask, params.max_spread, buy_yes, buy_no)
        if pick is not None:
            buy_yes, buy_no, yes_size, no_size = pick

    # Bid side.
    if no_pos >= min_order:
        # SELL No at 1 - bid (equivalent to a Yes bid). Uses inventory, no cash.
        px = round(1 - bid, 6)
        if no_entry is not None:
            px = max(px, ceil_tick(no_entry + settings.exit_edge, tick))
        quotes.append(Quote("NO", "SELL", round(min(px, 1 - tick), 6), math.floor(no_pos * 100) / 100))
    elif buy_yes:
        cost = yes_size * bid
        if cost > budget + EPS:
            yes_size, cost = size, size * bid
        if cost <= budget + EPS:
            quotes.append(Quote("YES", "BUY", bid, yes_size))
            budget -= cost

    # Ask side.
    if yes_pos >= min_order:
        px = ask
        if yes_entry is not None:
            px = max(px, ceil_tick(yes_entry + settings.exit_edge, tick))
        quotes.append(Quote("YES", "SELL", round(min(px, 1 - tick), 6), math.floor(yes_pos * 100) / 100))
    elif buy_no:
        no_price = round(1 - ask, 6)
        cost = no_size * no_price
        if cost > budget + EPS:
            no_size, cost = size, size * no_price
        if cost <= budget + EPS:
            quotes.append(Quote("NO", "BUY", no_price, no_size))
            budget -= cost
    return quotes


@dataclass
class JumpGuard:
    """Pull quotes when the mid moves more than `threshold` within `window_s`, then wait `cooldown_s`."""
    threshold: float = 0.03
    window_s: float = 60.0
    cooldown_s: float = 600.0
    history: list[tuple[float, float]] = field(default_factory=list)
    paused_until: float = 0.0

    def update(self, now: float, mid: float) -> bool:
        """Record a mid. Returns True if quoting is allowed."""
        self.history.append((now, mid))
        self.history = [(t, m) for t, m in self.history if now - t <= self.window_s]
        if max(m for _, m in self.history) - min(m for _, m in self.history) > self.threshold + EPS:
            self.paused_until = now + self.cooldown_s
            self.history = [(now, mid)]
        return now >= self.paused_until


def diff_orders(open_orders: list[dict], wanted: list[Quote], token_ids: dict[str, str],
                now: float | None = None, min_life_s: float = 0.0):
    """Return (order_ids_to_cancel, quotes_to_post).

    open_orders: CLOB open-order dicts (asset_id, side, price, original_size, size_matched, id).
    An existing order is kept if it matches a wanted quote's token, side and price and still has
    at least 90% of the wanted size left and will not expire within `min_life_s`; everything else is
    cancelled (so expiring GTD orders are renewed before they lapse).
    """
    by_id = {v: k for k, v in token_ids.items()}
    want = {q.key(): q for q in wanted}
    keep: set = set()
    cancel: list[str] = []
    for o in open_orders:
        tok = by_id.get(o.get("asset_id"))
        k = (tok, str(o.get("side", "")).upper(), round(float(o.get("price", 0)), 4))
        left = float(o.get("original_size", 0)) - float(o.get("size_matched", 0))
        q = want.get(k)
        exp = float(o.get("expiration") or 0)
        fresh = now is None or exp == 0 or exp - now >= min_life_s
        if q is not None and k not in keep and left >= 0.9 * q.size - EPS and fresh:
            keep.add(k)
        else:
            cancel.append(o["id"])
    post = [q for k, q in want.items() if k not in keep]
    return cancel, post


def estimate_share(book: Book, params: RewardParams, our_q: float) -> float:
    """Rough share of the market's reward pool for our quotes (others estimated from aggregated levels)."""
    mid = book.mid
    if mid is None:
        return 0.0
    v = params.max_spread
    q1 = sum(order_score(v, (mid - p) * 100) * s for p, s in book.bids if s >= params.min_size)
    q2 = sum(order_score(v, (p - mid) * 100) * s for p, s in book.asks if s >= params.min_size)
    others = max(min(q1, q2), max(q1, q2) / 3) if 0.10 <= mid <= 0.90 else min(q1, q2)
    return our_q / (our_q + others) if our_q + others > 0 else 0.0


def our_q(book: Book, quotes: list[Quote], params: RewardParams) -> float:
    """Our Q_min for a set of quotes (two-sided score, or one-sided / 3 when mid is in [0.10, 0.90])."""
    mid = book.mid
    if mid is None:
        return 0.0
    q_bid = q_ask = 0.0
    for q in quotes:
        yes_px = q.price if q.token == "YES" else 1 - q.price
        is_bid = (q.token == "YES") == (q.side == "BUY")
        spread_c = abs(mid - yes_px) * 100
        s = order_score(params.max_spread, spread_c) * (q.size if q.size >= params.min_size else 0)
        if is_bid:
            q_bid += s
        else:
            q_ask += s
    if 0.10 <= mid <= 0.90:
        return max(min(q_bid, q_ask), max(q_bid, q_ask) / 3)
    return min(q_bid, q_ask)


# ---- v1.61: fill risk from the queue in front of us and the last hour's sells ----------------------
FILL_RISK_HAIRCUT = 0.9       # rewards paid came to ~90% of the estimate (Dec 3-10)


def queue_ahead(book: Book, token: str, price: float, tick: float, own: float = 0.0) -> float:
    """Shares a seller must fill before reaching a bid of ours at `price` on `token`: every bid
    above it plus what already waits at that price (we join the back), minus our own order there."""
    if token == "YES":
        q = sum(s for p, s in book.bids if p >= price - tick / 2)
    else:
        q = sum(s for p, s in book.asks if p <= 1 - price + tick / 2)
    return max(0.0, q - own)


def fill_loss_day(sells: list[float], q_ahead: float, size: float, window_s: float,
                  loss_per_share: float) -> float:
    """$/day a bid is expected to lose to fills, from the sells of the last `window_s` seconds: each
    sell reaches us only with the part bigger than the queue in front, up to our size (Dec 10
    replay: the last hour predicted 262 shares vs 333 real; a 72 h average predicted 35)."""
    if not sells or window_s <= 0:
        return 0.0
    shares = sum(min(max(s - q_ahead, 0.0), size) for s in sells)
    return shares * 86400.0 / window_s * loss_per_share


def fill_risk_pick(book: Book, params: RewardParams, tick: float, q: "Quote", sells: list[float],
                   window_s: float, loss_per_share: float, own: float = 0.0, extra_ticks: int = 1):
    """v1.61: for one buy quote, the price (this one, or up to `extra_ticks` ticks further back inside
    the reward band) with the best expected reward minus fill loss per day, or None when every
    option loses money. Returns (quote or None, info dict)."""
    mid = book.mid
    if mid is None:
        return q, {}
    tm = mid if q.token == "YES" else 1 - mid
    lo = ceil_tick(tm - params.max_spread / 100.0 + tick / 2, tick)
    best, info, opts = None, {}, []
    for k in range(extra_ticks + 1):
        px = round(q.price - k * tick, 6)
        if px < lo - EPS or px <= 0:
            break
        qk = Quote(q.token, q.side, px, q.size)
        ahead = queue_ahead(book, q.token, px, tick, own if k == 0 else 0.0)
        r = estimate_share(book, params, our_q(book, [qk], params)) * params.daily_rate * FILL_RISK_HAIRCUT
        loss = fill_loss_day(sells, ahead, q.size, window_s, loss_per_share)
        opts.append((r - loss, k, qk, ahead, r, loss))
    if not opts:
        return q, {}
    net, k, qk, ahead, r, loss = max(opts, key=lambda o: (o[0], -o[1]))
    info = {"ticks_back": k, "q_ahead": round(ahead, 1), "reward_day": round(r, 3),
            "loss_day": round(loss, 3), "biggest_sell": round(max(sells), 1) if sells else 0.0}
    if net <= 0 and loss > 0:
        return None, info
    return qk, info
