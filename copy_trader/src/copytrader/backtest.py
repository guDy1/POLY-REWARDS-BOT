"""Simulate copying a wallet with delay, slippage and fees.

TODO: replace the flat slippage assumption with the real price `copy_delay_s` after each fill
(CLOB price history), and mark open positions at resolution.
"""
from dataclasses import dataclass

from .config import settings


@dataclass
class BacktestResult:
    wallet: str
    n_trades: int
    trader_pnl: float
    copy_pnl: float

    @property
    def passes(self) -> bool:
        return self.n_trades >= settings.min_trades and self.copy_pnl > 0


def copied_price(price: float, side: str) -> float:
    """Price we'd get: worse than the trader's by slippage, plus fee."""
    cost = (settings.slippage_bps + settings.fee_bps) / 10_000
    return min(0.999, price * (1 + cost)) if side == "BUY" else max(0.001, price * (1 - cost))


def run(wallet: str, trades: list[dict], resolutions: dict[str, float]) -> BacktestResult:
    """`resolutions` maps asset id -> final payout (1.0 or 0.0). Unresolved assets are skipped."""
    trader = copy = 0.0
    n = 0
    for t in trades:
        payout = resolutions.get(t["asset"])
        if payout is None:
            continue
        size, price, side = float(t["size"]), float(t["price"]), t["side"]
        sign = 1 if side == "BUY" else -1
        trader += sign * (payout - price) * size
        copy += sign * (payout - copied_price(price, side)) * size * settings.copy_fraction
        n += 1
    return BacktestResult(wallet, n, trader, copy)
