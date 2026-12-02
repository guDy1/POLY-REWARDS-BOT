"""Thin client for Polymarket's public Data API (no auth needed)."""
import requests

DATA_API = "https://data-api.polymarket.com"
_session = requests.Session()


def _get(path: str, **params):
    r = _session.get(f"{DATA_API}{path}", params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def trades(user: str, limit: int = 500, offset: int = 0) -> list[dict]:
    """Fills for a wallet, newest first."""
    return _get("/trades", user=user, limit=limit, offset=offset)


def recent_trades(limit: int = 500) -> list[dict]:
    """Latest fills across all markets, used to find active wallets."""
    return _get("/trades", limit=limit)


def positions(user: str) -> list[dict]:
    return _get("/positions", user=user)
