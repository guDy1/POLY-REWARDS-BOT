"""v1.53: deposits never count as P&L: the bot checks right away at stop and at start, and the panel
takes cash changes the wallet's record doesn't explain out of a session's P&L."""
import time

import pytest

from rewards_bot import bot as bot_mod, config as config_mod, history

cp = pytest.importorskip("control_panel")


def test_cash_flow_points_match_cash_flows():
    act = [{"type": "TRADE", "side": "BUY", "usdc_size": 5, "timestamp": 10},
           {"type": "TRADE", "side": "SELL", "usdc_size": 7, "timestamp": 20},
           {"type": "REWARD", "usdc_size": 1.5, "timestamp": 30}, {"type": "OTHER", "usdc_size": 9, "timestamp": 40}]
    assert history.cash_flow_points(act) == [(10, -5), (20, 7), (30, 1.5)]
    assert history.cash_flows(act, 10, 30) == 8.5


def session(cash_pts, pnl, transfers=()):
    return {"cash_pts": cash_pts, "pnl": pnl, "pnl_base": pnl, "rewards": 0.0, "start_equity": 25.29,
            "transfers": list(transfers), "eq_days": {cp.local_day(cash_pts[-1][0]): (pnl, 40.8)},
            "secs": 3600, "per_h": pnl, "total": pnl}


def test_panel_takes_a_missed_deposit_out_of_the_pnl():
    t = 1796792000.0                                           # Dec 9 ~04:53Z
    pts = [(t, 14.55), (t + 600, 14.55), (t + 645, 32.30), (t + 900, 32.30)]   # +17.75, no trades
    s = session(pts, 15.52)
    cp.missed_transfers([s], [(t - 100, -5.0)])                 # a trade before the session: ignored
    assert s["pnl"] == pytest.approx(-2.23) and s["found_after"] == 17.75
    assert s["transfers"][-1][:2] == (t + 645, 17.75)
    rows, _ = cp.transfer_rows([dict(s, start=t, start_equity=23.06)])
    assert "found afterwards" in rows[-1]["what"]
    assert sum(d["trading"] for d in cp.daily_rows([s])) == pytest.approx(-2.23)


def test_panel_leaves_explained_and_logged_cash_alone():
    t = 1796792000.0
    s = session([(t, 20.0), (t + 60, 14.0), (t + 120, 21.0)], 1.0)
    cp.missed_transfers([s], [(t + 30, -6.0), (t + 90, 7.0)])  # a buy then a sale
    assert s["pnl"] == 1.0 and "found_after" not in s
    s2 = session([(t, 20.0), (t + 60, 37.75)], 0.0, transfers=[(t + 60, 17.75, t, t + 60)])
    cp.missed_transfers([s2], [(t - 5, 1.0)])                   # the bot logged it already
    assert s2["pnl"] == 0.0 and "found_after" not in s2


class Client:
    def __init__(self, cash):
        self.c = cash

    def get_balance_allowance(self, params):
        return {"balance": str(int(self.c * 1e6))}


def test_bot_checks_for_a_deposit_at_stop(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    b.cfg.funder = "0xabc"
    b.client = Client(32.30)
    t0 = time.time() - 240
    b.state.data.update(start_equity=23.06, deposits_checked=[t0, 14.55])
    monkeypatch.setattr(history, "fetch_activity", lambda addr, pages=20, since=None: [])
    b.final_transfer_check()
    assert b.state.data["deposits"] == 17.75 and b.state.data["start_equity"] == pytest.approx(40.81)
    assert '"event": "deposit"' in (tmp_path / "events.jsonl").read_text()


def test_bot_checks_the_stopped_time_right_away_at_start(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    b.cfg.funder = "0xabc"
    b.state.data.update(start_equity=23.06, deposits_checked=[time.time() - 600, 14.55])
    monkeypatch.setattr(history, "fetch_activity", lambda addr, pages=20, since=None: [])
    b.seed_balance(32.30, time.time())
    assert b.state.data["deposits"] == 17.75


def test_calendar_weeks_and_cumulative_pnl():
    rows = [{"day": "2026-12-08", "trading": -1.0, "total": 2.0}, {"day": "2026-12-09", "trading": 0.5, "total": 1.0}]
    weeks = cp.calendar_weeks(rows, 2026, 12)
    assert weeks[0][0] == (0, None) and weeks[0][1] == (1, None)          # Dec 2026 starts on a Tuesday
    cells = {d: r for w in weeks for d, r in w if d}
    assert cells[8]["total"] == 2.0 and cells[9]["total"] == 1.0 and cells[10] is None
    assert cp.cumulative_pnl(list(reversed(rows))) == [("2026-12-07", 0.0, 0.0), ("2026-12-08", -1.0, 2.0),
                                                      ("2026-12-09", -0.5, 3.0)]   # v1.58: starts at $0
    assert cp.pnl_color(None, 1) == "#f1f3f4" and cp.pnl_color(1.0, 1.0) == "#1e8e3e"
    assert cp.pnl_color(-1.0, 1.0) == "#c5221f"


class FakeCanvas:
    def __init__(self, w=600, h=320):
        self.items, self.w, self.h = [], w, h

    def delete(self, *_):
        self.items = []

    def winfo_width(self):
        return self.w

    def winfo_height(self):
        return self.h

    def cget(self, k):                       # v1.57: charts have a fixed size
        return {"width": self.w, "height": self.h}[k]

    def bbox(self, *_):
        return None

    def tag_bind(self, *a):
        pass

    def config(self, **k):
        pass

    def __getattr__(self, name):
        if name.startswith("create_"):
            return lambda *a, **k: self.items.append((name, a, k))
        raise AttributeError(name)


class FakeLabel:
    def config(self, **k):
        self.text = k.get("text")


def test_calendar_and_graph_draw(monkeypatch):
    t = object.__new__(cp.ResultsTab)
    t.app = type("A", (), {"font": "Arial"})()
    t.cal, t.graph, t.month_lbl = FakeCanvas(), FakeCanvas(), FakeLabel()
    t.rvf, t.mkt, t.scat, t.heat = FakeCanvas(), FakeCanvas(), FakeCanvas(), FakeCanvas()
    t.hidden, t.hist, t.data_dir = {}, {}, ""
    t.day_rows = [{"day": "2026-12-08", "trading": -1.0, "total": 2.0},
                  {"day": "2026-12-09", "trading": -2.23, "total": -1.5}]
    t.month = (2026, 12)
    t.draw_calendar()
    texts = [a[2]["text"] for a in [(n, a, k) for n, a, k in t.cal.items] if a[0] == "create_text"]
    assert "+$2.00" in texts and "-$1.50" in texts and "December 2026" in t.month_lbl.text
    t.draw_graph()
    assert sum(1 for n, *_ in t.graph.items if n == "create_line") >= 7         # grid, zero line, 2 series
    t.move_month(1)
    assert t.month == (2027, 1)
    t.day_rows = []
    t.draw_graph()
    assert any(k.get("text") == "no days yet" for n, a, k in t.graph.items)
