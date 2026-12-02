"""Find and score directional traders."""
from collections import defaultdict
from dataclasses import dataclass

from . import api


@dataclass
class TraderScore:
    wallet: str
    n_trades: int
    volume: float
    directional_ratio: float  # 1.0 = always one side per market, 0.5 = holds both sides equally


def directional_ratio(trades: list[dict]) -> float:
    """Share of each market's volume on the wallet's dominant outcome, averaged over markets."""
    per_market: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for t in trades:
        per_market[t["conditionId"]][t.get("outcome", "")] += float(t["size"]) * float(t["price"])
    if not per_market:
        return 0.0
    ratios = [max(v.values()) / sum(v.values()) for v in per_market.values() if sum(v.values()) > 0]
    return sum(ratios) / len(ratios) if ratios else 0.0


def score(wallet: str) -> TraderScore:
    tr = api.trades(wallet)
    vol = sum(float(t["size"]) * float(t["price"]) for t in tr)
    return TraderScore(wallet, len(tr), vol, directional_ratio(tr))


def candidates(limit: int = 50) -> list[str]:
    seen: list[str] = []
    for t in api.recent_trades(limit=1000):
        w = t.get("proxyWallet")
        if w and w not in seen:
            seen.append(w)
        if len(seen) >= limit:
            break
    return seen


def discover(limit: int = 50, min_directional: float = 0.9) -> list[TraderScore]:
    scored = [score(w) for w in candidates(limit)]
    return sorted((s for s in scored if s.directional_ratio >= min_directional), key=lambda s: -s.volume)
