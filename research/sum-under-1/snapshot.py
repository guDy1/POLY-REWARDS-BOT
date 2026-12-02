import json, sys, time
from common import *
t0=time.time(); evs = load_events(); gs = groups(evs)
toks = {t for g in gs for leg in g["legs"] for t in leg[:2]}
print(f"events={len(evs)} negrisk_sets={len(gs)} augmented={sum(g['augmented'] for g in gs)} tokens={len(toks)}", flush=True)
bk = books(toks); print(f"books fetched {len(bk)} in {time.time()-t0:.0f}s", flush=True)
from collections import Counter
sch = Counter(json.dumps(l[2],sort_keys=True) for g in gs for l in g["legs"]); print("fee schedules:", sch.most_common(6))
rows=[]
for g in gs:
    if any(l[0] not in bk or l[1] not in bk for l in g["legs"]): continue
    sc=[l[2] for l in g["legs"]]
    yes_asks=[bk[l[0]][0] for l in g["legs"]]; no_asks=[bk[l[1]][0] for l in g["legs"]]
    yb=walk(yes_asks, sc, 1.0, "buy"); nb=walk(no_asks, sc, g["n"]-1, "buy")
    sy = sum(a[0][0] for a in yes_asks if a) if all(yes_asks) else None
    sn = sum(a[0][0] for a in no_asks if a) if all(no_asks) else None
    rows.append(dict(title=g["title"], slug=g["slug"], n=g["n"], aug=g["augmented"], closed_legs=g["closed_legs"], vol24=g["vol24"],
                     yes_ask_sum=sy, no_ask_sum=sn, yes=yb, no=nb))
json.dump(rows, open(sys.argv[1] if len(sys.argv)>1 else "snap.json","w"))
def show(key, label):
    hits=[r for r in rows if r[key] and r[key]["gross_gap"]>0]
    print(f"\n{label}: gross gap>0 in {len(hits)} sets; net-of-fee profitable size>0 in {sum(1 for r in hits if r[key]['sets']>0)}")
    for r in sorted(hits, key=lambda r:-r[key]["profit"])[:15]:
        x=r[key]; print(f"  n={r['n']:3d} aug={int(r['aug'])} gross={x['gross_gap']:.4f} net={x['net_gap']:.4f} sets={x['sets']:.1f} cost=${x['cost']:.2f} profit=${x['profit']:.2f} vol24=${r['vol24']:.0f} | {r['title'][:60]}")
show("yes","BUY ALL YES (cost<1)"); show("no","BUY ALL NO (cost<n-1)")
