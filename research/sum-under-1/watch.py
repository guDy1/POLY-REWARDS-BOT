"""Watch every non-augmented neg-risk set over the public WS and log each net-of-fee
arbitrage window (buy all YES < $1, or buy all NO < $(n-1)) with its duration and depth."""
import asyncio, json, sys, time, websockets
from common import *
DUR = float(sys.argv[1]); OUT = open(sys.argv[2], "a")
MIN_PROFIT = 0.01
evs = load_events(); gs = [g for g in groups(evs) if not g["augmented"]]
by_tok = {}
for i, g in enumerate(gs):
    for l in g["legs"]:
        by_tok.setdefault(l[0], []).append(i); by_tok.setdefault(l[1], []).append(i)
toks = list(by_tok); print(f"sets={len(gs)} tokens={len(toks)}", flush=True)
asks = {}; bids = {}
openw = {}; stats = dict(msgs=0, opens=0)
def setbook(t, side, lv):
    (asks if side == "a" else bids)[t] = {float(x["price"]): float(x["size"]) for x in lv}
def emit(r): OUT.write(json.dumps(r) + "\n"); OUT.flush()
def check(i, now):
    g = gs[i]; sc = [l[2] for l in g["legs"]]
    for side, idx, pay in (("yes", 0, 1.0), ("no", 1, g["n"] - 1)):
        lv = []
        for l in g["legs"]:
            b = asks.get(l[idx])
            if not b: lv = None; break
            lv.append(sorted((p, s) for p, s in b.items() if s > 0))
        if lv is None or any(not x for x in lv): continue
        # sanity: crossed book on a leg => missed update, skip
        if any(bids.get(l[idx]) and max((p for p,s in bids[l[idx]].items() if s>0), default=0) >= lv[k][0][0] for k,l in enumerate(g["legs"])): continue
        w = walk(lv, sc, pay, "buy"); key = (i, side)
        on = w and w["profit"] >= MIN_PROFIT
        if on:
            st = openw.get(key)
            if not st:
                openw[key] = dict(t0=now, peak=w["profit"], sets=w["sets"], cost=w["cost"], net=w["net_gap"], gross=w["gross_gap"])
                stats["opens"] += 1
                emit(dict(ev="open", t=now, title=g["title"], side=side, n=g["n"], **{k: round(v, 4) for k, v in w.items()}))
            elif w["profit"] > st["peak"]:
                st.update(peak=w["profit"], sets=w["sets"], cost=w["cost"], net=w["net_gap"])
        elif key in openw:
            st = openw.pop(key)
            emit(dict(ev="close", t=now, title=g["title"], side=side, n=g["n"], dur=round(now - st["t0"], 3),
                      peak_profit=round(st["peak"], 4), sets=round(st["sets"], 2), cost=round(st["cost"], 2), net_gap=round(st["net"], 4), gross_gap=round(st["gross"],4)))
async def conn(chunk, end):
    while time.time() < end:
        try:
            async with websockets.connect("wss://ws-subscriptions-clob.polymarket.com/ws/market", max_size=2**25, ping_interval=None) as ws:
                await ws.send(json.dumps({"assets_ids": chunk, "type": "market"}))
                async def pinger():
                    while True: await asyncio.sleep(10); await ws.send("PING")
                pt = asyncio.create_task(pinger())
                while time.time() < end:
                    try: raw = await asyncio.wait_for(ws.recv(), timeout=max(1, end - time.time()))
                    except asyncio.TimeoutError: break
                    if raw == "PONG": continue
                    now = time.time(); stats["msgs"] += 1
                    msgs = json.loads(raw); msgs = msgs if isinstance(msgs, list) else [msgs]
                    touched = set()
                    for m in msgs:
                        et = m.get("event_type")
                        if et == "book":
                            t = m["asset_id"]; setbook(t, "a", m.get("asks") or m.get("sells") or []); setbook(t, "b", m.get("bids") or m.get("buys") or []); touched.add(t)
                        elif et == "price_change":
                            for ch in m.get("price_changes") or m.get("changes") or []:
                                t = ch.get("asset_id") or m.get("asset_id")
                                d = (asks if ch["side"] == "SELL" else bids).setdefault(t, {})
                                d[float(ch["price"])] = float(ch["size"]); touched.add(t)
                    for i in {i for t in touched for i in by_tok.get(t, [])}: check(i, now)
                pt.cancel()
        except Exception as e:
            print("ws err", repr(e), flush=True); await asyncio.sleep(3)
async def main():
    end = time.time() + DUR
    async def rep():
        while time.time() < end:
            await asyncio.sleep(300); print(time.strftime("%H:%M:%S"), stats, "open now", len(openw), flush=True)
    await asyncio.gather(rep(), *[conn(toks[i:i+500], end) for i in range(0, len(toks), 500)])
    for (i, side), st in openw.items():
        emit(dict(ev="still_open_at_end", title=gs[i]["title"], side=side, dur=round(time.time()-st["t0"],1), peak_profit=round(st["peak"],4), sets=st["sets"], net_gap=round(st["net"],4)))
    print("done", stats, flush=True)
asyncio.run(main())
