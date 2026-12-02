import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


@dataclass(frozen=True)
class Settings:
    copy_delay_s: float = _f("COPY_DELAY_S", 30)
    copy_fraction: float = _f("COPY_FRACTION", 0.05)
    max_position_usdc: float = _f("MAX_POSITION_USDC", 50)
    fee_bps: float = _f("FEE_BPS", 0)
    slippage_bps: float = _f("SLIPPAGE_BPS", 100)
    min_trades: int = int(_f("MIN_TRADES", 30))
    live: bool = os.getenv("LIVE", "0") == "1"


settings = Settings()
