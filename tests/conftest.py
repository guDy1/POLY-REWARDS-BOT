"""Tests never reach Polymarket: the batched book read (POST /books, v1.55) fails unless a test
fakes it, so the scanner falls back to the single-book reads the tests fake."""
import pytest


@pytest.fixture(autouse=True)
def _no_batch_books(monkeypatch):
    from rewards_bot import polymarket as pm

    def offline(ids):
        raise ConnectionError("no network in tests")
    monkeypatch.setattr(pm, "order_books", offline)
