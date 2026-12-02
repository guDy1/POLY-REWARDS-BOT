import json, time, requests
S = requests.Session(); S.headers["User-Agent"] = "research-client/1.0"
GAMMA = "https://gamma-api.polymarket.com"; CLOB = "https://clob.polymarket.com"

def fee_per_share(p, sched):
    """Taker fee in USDC per share bought at price p (Polymarket: C*rate*(p(1-p))^exp)."""
    if not sched: return 0.0
    return sched.get("rate", 0) * (p * (1 - p)) ** sched.get("exponent", 1)

def load_events(max_off=4900):
    out, off = [], 0
    while off <= max_off:
        r = S.get(f"{GAMMA}/events", params=dict(limit=100, offset=off, closed="false", active="true",
                  order="volume24hr", ascending="false"), timeout=30).json()
        if not isinstance(r, list) or not r: break
        out += [e for e in r if e.get("negRisk") or e.get("enableNegRisk")]
        off += 100
        if len(r) < 100: break
    return out

def groups(events):
    """negRisk sets: list of dict(title, n, legs=[(yes,no,sched,question)], augmented, vol24)"""
    gs = []
    for ev in events:
        if not (ev.get("negRisk") or ev.get("enableNegRisk")): continue
        mk = [m for m in ev.get("markets", []) if m.get("active") and not m.get("closed") and m.get("enableOrderBook") and m.get("clobTokenIds")]
        allm = ev.get("markets", [])
        if len(mk) < 2: continue
        # if any market already resolved YES the set is dead; resolved-NO legs pay 0 and can be ignored
        legs = []
        for m in mk:
            t = json.loads(m["clobTokenIds"])
            legs.append((t[0], t[1], m.get("feeSchedule") if m.get("feesEnabled") else None, m.get("question") or m.get("groupItemTitle")))
        gs.append(dict(id=ev["id"], title=ev.get("title"), slug=ev.get("slug"), n=len(legs), legs=legs,
                       augmented=bool(ev.get("negRiskAugmented")), closed_legs=len(allm) - len(mk),
                       vol24=ev.get("volume24hr") or 0, end=ev.get("endDate")))
    return gs

def books(tokens):
    res = {}
    tokens = list(tokens)
    for i in range(0, len(tokens), 200):
        chunk = tokens[i:i+200]
        data = []
        for _ in range(4):
            try:
                r = S.post(f"{CLOB}/books", json=[{"token_id": t} for t in chunk], timeout=30)
                if r.status_code == 200: data = r.json(); break
            except Exception:
                pass
            time.sleep(1)
        for b in data:
            res[b["asset_id"]] = (sorted(((float(x["price"]), float(x["size"])) for x in b["asks"])),
                                  sorted(((float(x["price"]), float(x["size"])) for x in b["bids"]), reverse=True))
    return res

def walk(levels_per_leg, scheds, payout, side):
    """Buy one share of every leg repeatedly while marginal set cost (+taker fees) < payout.
    side='buy': levels are asks. Returns (sets, cost, profit, best_gross_gap, best_net_gap)."""
    lv = [list(l) for l in levels_per_leg]
    if any(not l for l in lv): return None
    def unit():
        return sum(l[0][0] for l in lv), sum(l[0][0] + fee_per_share(l[0][0], s) for l, s in zip(lv, scheds))
    g0, n0 = unit()
    sets = cost = 0.0
    while all(lv):
        g, n = unit()
        if n >= payout: break
        q = min(l[0][1] for l in lv)
        sets += q; cost += q * n
        for l in lv:
            l[0] = (l[0][0], l[0][1] - q)
            if l[0][1] <= 1e-9: l.pop(0)
    return dict(sets=sets, cost=cost, profit=sets * payout - cost, gross_gap=payout - g0, net_gap=payout - n0)
