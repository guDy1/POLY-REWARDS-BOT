"""v1.45: the deposit check runs a minute after a restart, reads enough history, and every
deposit/withdrawal is kept (transfers.csv, Results list)."""
import json

import control_panel as cp
from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import history


def test_restart_checks_the_stopped_time_right_away(tmp_path, monkeypatch):
    """v1.45 checked a minute after a restart; v1.53 checks at once (a reset right after lost it)."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "equity.csv").write_text("ts,cash,equity,pnl\n2026-12-03T23:46:49Z,12.8265,12.8265,0.0\n")
    cfg = config_mod.Config(dry_run=True, auto_markets=False, state_dir=state, funder="0xabc")
    b = bot_mod.Bot(cfg)
    b.state.data.update(start_equity=12.826494)
    now = 1796341609.0 + 20000
    asked = {}
    def act(addr, **k):
        asked.update(k)
        return [{"type": "TRADE", "side": "BUY", "usdc_size": 1.2413, "timestamp": now - 5000}]
    monkeypatch.setattr(history, "fetch_activity", act)
    b.seed_balance(22.5852, now)
    assert b.state.data["deposits"] == 11.0
    assert asked["since"] == 1796341609.0 and asked["pages"] > 1
    rows = (tmp_path / "transfers.csv").read_text().splitlines()
    assert rows[0].startswith("ts,type,usdc")
    assert rows[1].split(",")[1:4] == ["deposit", "11.00", "11.00"]
    b.check_balance(22.5852, now + 60)                            # not counted twice
    b.check_balance(22.5852, now + 120)
    assert b.state.data["deposits"] == 11.0


def test_fetch_activity_pages_back_to_since(monkeypatch):
    pages = [{"data": [{"timestamp": 900}, {"timestamp": 800}], "pagination": {"has_more": True, "next_cursor": "a"}},
             {"data": [{"timestamp": 700}, {"timestamp": 400}], "pagination": {"has_more": True, "next_cursor": "b"}},
             {"data": [{"timestamp": 300}], "pagination": {"has_more": False}}]
    calls = []
    monkeypatch.setattr(history, "_get", lambda path, params: calls.append(params) or pages[len(calls) - 1])
    out = history.fetch_activity("0x", pages=10, since=500)
    assert [r["timestamp"] for r in out] == [400, 700, 800, 900] and len(calls) == 2


def test_results_list_of_money_put_in():
    sess = [{"start": 100, "start_equity": 12.83, "end_equity": 22.59, "transfers": [(200, 11.0, 150, 190)]},
            {"start": 900, "start_equity": 17.59, "end_equity": 18.0, "transfers": []}]
    rows, put_in = cp.transfer_rows(sess)
    assert [r["type"] for r in rows] == ["start", "deposit", "between"]
    assert round(rows[2]["usdc"], 2) == -5.0 and round(put_in, 2) == 18.83


def test_session_summary_counts_deposits(tmp_path):
    (tmp_path / "equity.csv").write_text("ts,cash,equity,pnl\n2026-12-03T23:46:49Z,12.8,12.8,0.0\n"
                                         "2026-12-04T05:35:51Z,22.6,22.6,-1.2\n")
    (tmp_path / "events.jsonl").write_text(json.dumps({"ts": "2026-12-04T05:35:51Z", "event": "deposit",
                                                       "usdc": 11.0}) + "\n")
    sm = cp.session_summary(str(tmp_path))
    assert sm["deposits"] == 11.0 and sm["pnl"] == -1.2
    assert cp.ResultsTab.row(sm)[4] == cp.money(11.0, True)


def test_deposit_row_says_when_it_was_made():
    rows, _ = cp.transfer_rows([{"start": 100, "start_equity": 1.0, "end_equity": 1.0,
                                 "transfers": [(1796362551.0, 11.0, 1796341609.0, 1796362259.0)]}])
    assert rows[1]["what"].startswith("made between ")
