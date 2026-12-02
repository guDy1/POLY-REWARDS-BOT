"""REST fallback (WS host blocked here): sweep every non-augmented neg-risk set's books
in parallel, log each net-of-fee window with first/last seen time (resolution = sweep time)."""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
from common import *
DUR = float(sys.argv[1]); OUT = open(sys.argv[2], "a"); MIN_PROFIT = 0.01
gs = [g for g in groups(load_events()) if not g["augmented"]]
toks = list({t for g in gs for l in g["legs"] for t in l[:2]})
chunks = [toks[i:i+200] for i in range(0, len(toks), 200)]
print(f"sets={len(gs)} tokens={len(toks)}", flush=True)
openw = {}; end = time.time() + DUR; sweeps = 0; durs = []
def emit(r): OUT.write(json.dumps(r) + "\n"); OUT.flush()
with ThreadPoolExecutor(8) as ex:
    while time.time() < end:
        t0 = time.time(); bk = {}
        for part in ex.map(lambda c: books(c), chunks): bk.update(part)
        t1 = time.time(); durs.append(t1 - t0); sweeps += 1; seen = set()
        for i, g in enumerate(gs):
            sc = [l[2] for l in g["legs"]]
            for side, idx, pay in (("yes", 0, 1.0), ("no", 1, g["n"] - 1)):
                if any(l[idx] not in bk for l in g["legs"]): continue
                w = walk([bk[l[idx]][0] for l in g["legs"]], sc, pay, "buy")
                if not (w and w["profit"] >= MIN_PROFIT): continue
                key = (i, side); seen.add(key)
                st = openw.get(key)
                if not st:
                    openw[key] = dict(first=t1, last=t1, peak=w["profit"], sets=w["sets"], cost=w["cost"], net=w["net_gap"], gross=w["gross_gap"], obs=1)
                else:
                    st["last"] = t1; st["obs"] += 1
                    if w["profit"] > st["peak"]: st.update(peak=w["profit"], sets=w["sets"], cost=w["cost"], net=w["net_gap"])
        partial = len(bk) < 0.99 * len(toks)
        for key in ([] if partial else [k for k in openw if k not in seen]) + ([] if time.time() < end else list(openw)):
            if key not in openw: continue
            st = openw.pop(key); g = gs[key[0]]
            emit(dict(title=g["title"], slug=g["slug"], side=key[1], n=g["n"], first=st["first"], last=st["last"], obs=st["obs"],
                      seen_s=round(st["last"] - st["first"], 1), peak_profit=round(st["peak"], 4), sets=round(st["sets"], 2),
                      cost=round(st["cost"], 2), net_gap=round(st["net"], 4), gross_gap=round(st["gross"], 4), open_at_end=time.time() >= end))
        if sweeps % 50 == 1: print(time.strftime("%H:%M:%S"), f"sweep {sweeps} took {durs[-1]:.1f}s open={len(openw)}", flush=True)
print(f"done sweeps={sweeps} median sweep {sorted(durs)[len(durs)//2]:.1f}s", flush=True)
