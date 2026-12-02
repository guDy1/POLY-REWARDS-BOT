"""Copy loop: watch wallets and mirror new trades. Paper mode unless LIVE=1."""
import json
import time
from pathlib import Path

from . import api
from .config import settings


def mirror(trade: dict, paper: bool) -> None:
    usdc = min(float(trade["size"]) * float(trade["price"]) * settings.copy_fraction, settings.max_position_usdc)
    msg = f"{trade['side']} {trade.get('outcome')} @ {trade['price']} ~${usdc:.2f} ({trade.get('title', '')})"
    if paper or not settings.live:
        print("[paper]", msg)
        return
    raise NotImplementedError("Live orders via py-clob-client go here once a wallet passes the backtest.")


def run(watchlist: Path = Path("watchlist.json"), paper: bool = True, poll_s: float = 10) -> None:
    wallets = json.loads(watchlist.read_text())
    seen = {w: {t["transactionHash"] for t in api.trades(w, limit=50)} for w in wallets}
    while True:
        for w in wallets:
            for t in reversed(api.trades(w, limit=50)):
                if t["transactionHash"] not in seen[w]:
                    seen[w].add(t["transactionHash"])
                    mirror(t, paper)
        time.sleep(poll_s)
