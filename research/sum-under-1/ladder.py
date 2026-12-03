"""Cross-market logic check on 'by <date>' ladders (non-neg-risk events whose markets differ only by deadline).
YES(later deadline) + NO(earlier deadline) always pays >= $1, so cost < 1 after fees is an arb."""
import json
from common import *
evs, off = [], 0
while off <= 4900:
    r = S.get(f"{GAMMA}/events", params=dict(limit=100, offset=off, closed="false", active="true", order="volume24hr", ascending="false"), timeout=30).json()
    if not isinstance(r, list) or not r: break
    evs += [e for e in r if not (e.get("negRisk") or e.get("enableNegRisk")) and len(e.get("markets", [])) >= 2 and " by" in (e.get("title") or "").lower()]
    off += 100
ladders = []
for e in evs:
    ms = [m for m in e["markets"] if m.get("active") and not m.get("closed") and m.get("clobTokenIds") and m.get("endDate")]
    ends = {m["endDate"] for m in ms}
    if len(ms) >= 2 and len(ends) == len(ms): ladders.append((e, sorted(ms, key=lambda m: m["endDate"])))
toks = {t for _, ms in ladders for m in ms for t in json.loads(m["clobTokenIds"])}
print("ladder events", len(ladders), "tokens", len(toks))
bk = books(toks); hits = []
for e, ms in ladders:
    for a in range(len(ms)):
        for b in range(a + 1, len(ms)):
            ea, lb = ms[a], ms[b]
            no_early = json.loads(ea["clobTokenIds"])[1]; yes_late = json.loads(lb["clobTokenIds"])[0]
            if no_early not in bk or yes_late not in bk: continue
            sc = [ea.get("feeSchedule") if ea.get("feesEnabled") else None, lb.get("feeSchedule") if lb.get("feesEnabled") else None]
            w = walk([bk[no_early][0], bk[yes_late][0]], sc, 1.0, "buy")
            if w and w["gross_gap"] > 0: hits.append((w, e["title"], ea.get("groupItemTitle"), lb.get("groupItemTitle")))
print("pairs with gross gap > 0:", len(hits), " net-profitable:", sum(h[0]["sets"] > 0 for h in hits))
for w, t, x, y in sorted(hits, key=lambda h: -h[0]["profit"])[:10]:
    print(f"  gross={w['gross_gap']:.4f} net={w['net_gap']:.4f} sets={w['sets']:.1f} profit=${w['profit']:.2f} | {t[:50]} | NO {x} + YES {y}")
