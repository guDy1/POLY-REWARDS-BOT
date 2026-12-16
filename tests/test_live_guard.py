"""Live mode must refuse to trade where Polymarket's own location check says no."""
import json
import time
import types

import pytest

from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import polymarket as pm


def live_cfg(tmp_path):
    return config_mod.Config(dry_run=False, private_key="0x" + "1" * 64,
                             funder="0x" + "2" * 40, signature_type=2, bankroll=40, state_dir=tmp_path)


def test_blocked_location_refuses_before_any_client(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": True, "country": "BR", "region": "SP",
                                                 "ip": "203.0.113.9"})
    made = []
    monkeypatch.setattr(pm, "make_client", lambda cfg: made.append(1))
    with pytest.raises(SystemExit, match="does not accept orders from this location"):
        bot_mod.Bot(live_cfg(tmp_path))
    assert not made                                  # never even signs in
    status = json.loads((tmp_path / "bot_status.json").read_text())
    assert status["state"] == "crashed" and "BR-SP" in status["error"]
    log = (tmp_path / "events.jsonl").read_text()
    assert "203.0.113.9" not in log and "1111" not in log   # no IP, no key in the log


def test_failed_check_also_refuses(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("network down")
    monkeypatch.setattr(pm, "geoblock", boom)
    with pytest.raises(SystemExit, match="Not starting live"):
        bot_mod.Bot(live_cfg(tmp_path))


class FakeClient:
    def __init__(self):
        self.cancelled = 0

    def cancel_all(self):
        self.cancelled += 1


def test_allowed_location_starts_and_later_block_stops(tmp_path, monkeypatch):
    answers = [{"blocked": False, "country": "PT", "region": ""}]
    monkeypatch.setattr(pm, "geoblock", lambda: answers[-1])
    client = FakeClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 40.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    assert b.client is client and b.live_region_gate()
    answers.append({"blocked": True, "country": "BR", "region": "SP"})
    b.last_region = 0                                # check is due
    assert not b.live_region_gate()
    assert client.cancelled == 1 and not b.running


def test_empty_wallet_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 0.0)
    with pytest.raises(SystemExit, match="with every SIGNATURE_TYPE"):
        bot_mod.Bot(live_cfg(tmp_path))


class SigClient(FakeClient):
    def __init__(self, sig):
        super().__init__()
        self.sig = sig
        self.synced = 0

    def update_balance_allowance(self, params):
        self.synced += 1


def test_wrong_signature_type_is_detected(tmp_path, monkeypatch):
    """The money sits in the wallet Polymarket derives for type 3; .env says 2."""
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: SigClient(cfg.signature_type))
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 24.98 if self.client.sig == 3 else 0.0)
    b = bot_mod.Bot(live_cfg(tmp_path))                  # live_cfg uses signature_type=2
    assert b.cfg.signature_type == 3 and b.client.sig == 3
    log = (tmp_path / "events.jsonl").read_text()
    assert "signature_type_detected" in log and '"cash": 24.98' in log


def test_whole_balance_sizes_from_the_account(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: SigClient(cfg.signature_type))
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 24.98)
    cfg = live_cfg(tmp_path)
    cfg.bankroll_all, cfg.bankroll, cfg.max_markets = True, 0.0, 4
    b = bot_mod.Bot(cfg)
    assert (b.cfg.bankroll, b.cfg.reserve, b.cfg.max_market_usd, b.cfg.max_loss) == (24.98, 1.0, 6.0, 2.5)
    assert b.settings.max_market_usd == 6.0


def test_whole_balance_is_live_only(monkeypatch):
    monkeypatch.setenv("BANKROLL", "all")
    monkeypatch.setenv("DRY_RUN", "true")
    with pytest.raises(SystemExit, match="only works in live mode"):
        config_mod.load()


def test_whole_balance_uses_the_typed_stop_loss(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: SigClient(cfg.signature_type))
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 24.98)
    cfg = live_cfg(tmp_path)
    cfg.bankroll_all, cfg.bankroll, cfg.max_markets, cfg.stop_loss = True, 0.0, 4, "$3"
    assert bot_mod.Bot(cfg).cfg.max_loss == 3.0


def test_bad_stop_loss_is_refused(monkeypatch):
    monkeypatch.setenv("STOP_LOSS", "ten")
    with pytest.raises(SystemExit, match="STOP_LOSS"):
        config_mod.load()


class RejectingClient(FakeClient):
    def create_order(self, args):
        return types.SimpleNamespace(signature="0x00")

    def post_order(self, order, kind, post_only=False):
        raise RuntimeError("PolyApiException[status_code=400, error_message={'error': 'invalid "
                           "POLY_1271 signature: signature does not match order hash'}]")


def test_repeated_signature_rejections_stop_the_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = RejectingClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 25.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    info = types.SimpleNamespace(yes_token="1", no_token="2", condition_id="c", slug="m", protocol="v1")
    q = types.SimpleNamespace(token="YES", side="BUY", price=0.5, size=20)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            b.post(info, q)
    with pytest.raises(SystemExit, match="rejected 3 orders in a row"):
        b.post(info, q)
    assert client.cancelled == 1
    status = json.loads((tmp_path / "bot_status.json").read_text())
    assert status["state"] == "crashed"


# ----- deposit wallet (SIGNATURE_TYPE=3) checks on Polygon, with a fake chain -----
from rewards_bot import wallet  # noqa: E402

KEY = "0x" + "3" * 64


def signed_order(signature_type=3):
    from eth_account import Account
    from py_clob_client_v2.order_utils.exchange_order_builder_v2 import ExchangeOrderBuilderV2
    from py_clob_client_v2.order_utils.model.order_data_v2 import OrderDataV2
    from py_clob_client_v2.signer import Signer
    wallet.install_hooks()
    w = "0x" + "4" * 40
    b = ExchangeOrderBuilderV2("0xe3333700cA9d93003F00f0F71f8515005F6c00Aa", 137, Signer(KEY, 137),
                               domain_version="3")
    od = OrderDataV2(maker=w, signer=w, tokenId="123", makerAmount="1000000", takerAmount="2000000",
                     side=0, signatureType=signature_type, timestamp="1", builder="0x" + "0" * 64)
    order = b.build_signed_order(od)
    return w, Account.from_key(KEY).address, wallet.last_typed, order.signature


def fake_chain(monkeypatch, code="0x6080", accepts=(), owner=None):
    def rpc(method, params):
        if method == "eth_getCode":
            return code
        data = params[0]["data"]
        if data == wallet.OWNER:
            return "0x" + (owner or "0" * 40)[-40:].rjust(64, "0")
        sig = data[10 + 128:]
        ok = any(s[2:].lower() in sig.lower() for s in accepts)
        return "0x" + (wallet.MAGIC if ok else "ffffffff") + "0" * 56
    monkeypatch.setattr(wallet, "rpc", rpc)


def test_wallet_accepting_the_library_signature(monkeypatch):
    w, me, typed, sig = signed_order()
    fake_chain(monkeypatch, accepts=[sig])
    assert wallet.diagnose(w, me, typed, sig, KEY)["verdict"] == "ok"


def test_wallet_taking_only_a_plain_signature_switches_format(monkeypatch):
    w, me, typed, sig = signed_order()
    plain = wallet.plain_signature(typed, KEY)
    fake_chain(monkeypatch, accepts=[plain])
    assert wallet.diagnose(w, me, typed, sig, KEY)["verdict"] == "plain"
    try:
        wallet.plain_signatures = True
        assert signed_order()[3] != sig and len(signed_order()[3]) == 132
    finally:
        wallet.plain_signatures = False


def test_wallet_problems_are_named(monkeypatch):
    w, me, typed, sig = signed_order()
    fake_chain(monkeypatch, code="0x")
    res = wallet.diagnose(w, me, typed, sig, KEY)
    assert res["why"] == "not_deployed" and "Enable trading" in wallet.explain(res, w, me)
    fake_chain(monkeypatch, code="0xef0100" + "5" * 40)
    assert wallet.diagnose(w, me, typed, sig, KEY)["why"] == "eip7702"
    other = "0x" + "6" * 40
    fake_chain(monkeypatch, owner=other)
    res = wallet.diagnose(w, me, typed, sig, KEY)
    assert res["why"] == "wrong_owner" and "0x6666" in wallet.explain(res, w, me)


def test_no_rpc_does_not_block(monkeypatch):
    w, me, typed, sig = signed_order()

    def down(method, params):
        raise RuntimeError("no Polygon RPC answered")
    monkeypatch.setattr(wallet, "rpc", down)
    assert wallet.diagnose(w, me, typed, sig, KEY)["verdict"] == "unknown"


class RecordingClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.args = []

    def create_order(self, args):
        self.args.append(args)
        return types.SimpleNamespace(signature="0x00")

    def post_order(self, order, kind, post_only=False):
        return {"success": True, "orderID": "o1"}


def test_protocol_v2_markets_are_ordered_by_position_id(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = RecordingClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 25.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    q = types.SimpleNamespace(token="YES", side="BUY", price=0.5, size=20)
    v1 = types.SimpleNamespace(yes_token="11", no_token="12", condition_id="c", slug="m", protocol="v1")
    v2 = types.SimpleNamespace(yes_token="21", no_token="22", condition_id="d", slug="n", protocol="v2")
    assert b.post(v1, q) == "o1" and b.post(v2, q) == "o1"
    first, second = client.args
    assert (first.token_id, first.position_id) == ("11", None)
    assert (second.token_id, second.position_id) == (None, "21")


def test_market_info_reads_the_protocol(monkeypatch):
    m = {"tokens": [{"outcome": "Yes", "token_id": "1"}, {"outcome": "No", "token_id": "2"}],
         "version": "v2", "accepting_orders": True}
    monkeypatch.setattr(pm, "_get", lambda url, params=None: m)
    assert pm.market_info("c").protocol == "v2"
    m.pop("version")
    assert pm.market_info("c").protocol == "v1"


def test_open_orders_are_described_from_the_clob():
    o = {"side": "BUY", "asset_id": "21", "original_size": "20", "size_matched": "5", "price": "0.15"}
    assert bot_mod.describe_order(o, {"YES": "21", "NO": "22"}) == "BUY YES 15@0.15"
    assert bot_mod.describe_order({"side": "SELL", "outcome": "No", "original_size": "10", "price": "0.9"},
                                  {"YES": "1", "NO": "2"}) == "SELL NO 10@0.9"


def test_fast_check_slice_follows_the_interval(tmp_path):
    cfg = config_mod.Config(dry_run=True, state_dir=tmp_path)
    b = bot_mod.Bot.__new__(bot_mod.Bot)
    b.cfg = cfg
    for f, want in ((2.0, 0.4), (0.5, 0.1), (0.0, 0.5), (0.1, 0.05), (10, 0.5)):
        cfg.fast_check_s = f
        assert b.sleep_slice() == pytest.approx(want)


def test_live_fills_are_logged_from_position_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 25.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    b.infos = {"c": types.SimpleNamespace(yes_token="Y", no_token="N", slug="applied")}
    b.entry = {}
    b.note_live_fills({}, {"c": 0.2})                       # first look: baseline, no fill
    b.entry = {"Y": 0.19}
    b.note_live_fills({"Y": 20.0}, {"c": 0.185})            # bid filled
    b.note_live_fills({"Y": 20.0}, {"c": 0.185})            # nothing new
    b.note_live_fills({"Y": 0.0}, {"c": 0.21})              # sold
    fills = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()
             if '"fill"' in x]
    assert [(f["side"], f["size"], f["price"], f["held"]) for f in fills] == [
        ("BUY", 20.0, 0.19, 20.0), ("SELL", 20.0, 0.21, 0.0)]


def test_a_hedge_sale_is_logged_at_what_it_got_not_the_mid(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 25.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    b.infos = {"c": types.SimpleNamespace(yes_token="Y", no_token="N", slug="spacex")}
    b.entry = {"Y": 0.1}
    b.note_live_fills({"Y": 20.0}, {"c": 0.08})
    b.fill_px["Y"] = (time.time(), "SELL", 0.06)          # the hedge's market sell got 0.06
    b.note_live_fills({"Y": 0.0}, {"c": 0.075})
    sells = [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines()
             if '"fill"' in x and '"SELL"' in x]
    assert sells[0]["price"] == 0.06


def test_held_shares_use_up_the_market_budget():
    from rewards_bot.strategy import Book, QuoteSettings, RewardParams, desired_quotes
    assert bot_mod.held_value(20, 0, 0.19, None, 0.185) == pytest.approx(3.8)
    assert bot_mod.held_value(0, 10, None, None, 0.3) == pytest.approx(7.0)
    book = Book(bids=[(0.18, 500)], asks=[(0.19, 500)])
    s = QuoteSettings(max_market_usd=6.0 - 3.8)
    q = desired_quotes(book, RewardParams(20, 3.5, 5), 0.01, 20, 0, s, 5, yes_entry=0.19)
    assert [(x.side, x.token, x.price, x.size) for x in q] == [("SELL", "YES", 0.2, 20)]   # no new bid


class FillingClient(FakeClient):
    """Every bid we post is matched at once; the position feed shows it only later."""
    def __init__(self):
        super().__init__()
        self.n = 0

    def create_order(self, args):
        return types.SimpleNamespace(signature="0x00")

    def post_order(self, order, kind, post_only=False):
        self.n += 1
        return {"success": True, "orderID": f"o{self.n}"}


def test_a_matched_buy_is_not_bought_again_while_the_feed_lags(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = FillingClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 25.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    info = types.SimpleNamespace(yes_token="Y", no_token="N", condition_id="c", slug="isr", protocol="v1")
    q = types.SimpleNamespace(token="NO", side="BUY", price=0.103, size=50)
    oid = b.post(info, q)
    b.my_orders[oid] = {"cid": "c", "side": "BUY", "until": time.time() + 360}
    # next cycle: the order is gone from the book (matched), the feed still shows 0 shares
    assert b.check_buy_fills("c", [], {}, info) is True
    assert b.check_buy_fills("c", [], {}, info) is True           # still waiting
    # the shares show up: buys are decided by the budget again (held shares count there)
    assert b.check_buy_fills("c", [], {"N": 50.0}, info) is False
    assert "buy_filled_wait" in (tmp_path / "events.jsonl").read_text()


def test_our_own_cancel_is_not_a_fill(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = FillingClient()
    client.cancel_orders = lambda ids: {"canceled": ids, "not_canceled": {}}
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 25.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    info = types.SimpleNamespace(yes_token="Y", no_token="N", condition_id="c", slug="isr")
    b.my_orders["o1"] = {"cid": "c", "side": "BUY", "until": time.time() + 360}
    b.cancel(["o1"])
    assert b.check_buy_fills("c", [], {}, info) is False
    # a cancel Polymarket refused because the order was already matched does count
    client.cancel_orders = lambda ids: {"canceled": [], "not_canceled": {"o2": "matched"}}
    b.my_orders["o2"] = {"cid": "c", "side": "BUY", "until": time.time() + 360}
    b.cancel(["o2"])
    assert b.check_buy_fills("c", [], {}, info) is True


def test_markets_the_wallet_holds_are_loaded_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 9.73)
    monkeypatch.setattr(pm, "wallet_positions", lambda w: [
        {"token_id": "N1", "condition_id": "isr", "size": 100.0, "value": 10.5, "price": 0.105,
         "outcome": "No", "slug": "isr", "redeemable": False}])
    cfg = live_cfg(tmp_path)
    cfg.bankroll_all, cfg.bankroll, cfg.max_markets, cfg.auto_markets = True, 0.0, 4, False
    b = bot_mod.Bot(cfg)
    assert b.cfg.bankroll == 20.23                       # cash + the 100 NO, not just the cash
    info = pm.MarketInfo("isr", "isr", "q", "Y1", "N1", 0.001, 5, 50, 4.5, 10, True, None)
    monkeypatch.setattr(pm, "market_info", lambda cid: info)
    monkeypatch.setattr(bot_mod.Bot, "positions", lambda self: {"N1": 100.0})
    monkeypatch.setattr(bot_mod.Bot, "active_ids", lambda self: [])
    monkeypatch.setattr(bot_mod.Bot, "open_orders", lambda self, cid: [])
    b.refresh_infos()
    assert "isr" in b.infos and "isr" in b.exiting       # loaded, sell-only


class KillClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.sold = []

    def create_market_order(self, args):
        self.sold.append((args.token_id, args.position_id, args.amount, args.side))
        return "order"

    def post_order(self, order, kind, post_only=False):
        return {"success": True, "status": "matched", "orderID": "k"}


def test_kill_switch_cancels_and_sells_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = KillClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 0.0)      # all in positions: still allowed
    monkeypatch.setattr(pm, "wallet_positions", lambda w: [
        {"token_id": "N1", "condition_id": "isr", "size": 100.0, "value": 10, "price": 0.1,
         "outcome": "No", "slug": "isr", "redeemable": False},
        {"token_id": "Y2", "condition_id": "apd", "size": 20.004, "value": 3.7, "price": 0.185,
         "outcome": "Yes", "slug": "apd", "redeemable": False},
        {"token_id": "Z", "condition_id": "old", "size": 5, "value": 5, "price": 1,
         "outcome": "Yes", "slug": "old", "redeemable": True}])
    monkeypatch.setattr(pm, "market_info", lambda cid: types.SimpleNamespace(
        protocol="v2" if cid == "apd" else "v1"))
    cfg = live_cfg(tmp_path)
    cfg.kill = True
    res = bot_mod.Bot(cfg).kill_switch()
    assert client.cancelled == 1 and res == {"sold": 2, "failed": 0}
    assert sorted(client.sold, key=str) == sorted([("N1", None, 100.0, "SELL"),
                                                   (None, "Y2", 20.0, "SELL")], key=str)


def test_kill_file_makes_the_running_bot_sell_and_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = KillClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 5.0)
    monkeypatch.setattr(pm, "wallet_positions", lambda w: [
        {"token_id": "N1", "condition_id": "isr", "size": 100.0, "value": 10, "price": 0.1,
         "outcome": "No", "slug": "isr", "redeemable": False}])
    monkeypatch.setattr(pm, "market_info", lambda cid: types.SimpleNamespace(protocol="v1"))
    b = bot_mod.Bot(live_cfg(tmp_path))
    b.kill_file.touch()
    b.run_kill_file()
    assert client.sold == [("N1", None, 100.0, "SELL")]
    assert not b.running and not b.kill_file.exists()


def test_equity_counts_wallet_positions_not_loaded_yet(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 9.73)
    monkeypatch.setattr(pm, "wallet_positions", lambda w: [
        {"token_id": "N1", "condition_id": "isr", "size": 100.0, "value": 10.5, "price": 0.105,
         "outcome": "No", "slug": "isr", "redeemable": False, "avg": 0.12},
        {"token_id": "Y2", "condition_id": "apd", "size": 20.0, "value": 3.7, "price": 0.185,
         "outcome": "Yes", "slug": "apd", "redeemable": False, "avg": 0.2}])
    b = bot_mod.Bot(live_cfg(tmp_path))
    pos = b.positions()
    assert pos == {"N1": 100.0, "Y2": 20.0} and b.entry == {"N1": 0.12, "Y2": 0.2}
    # no market loaded yet: both positions still count, at Polymarket's price
    assert b.equity(9.73, pos, {}) == pytest.approx(9.73 + 10.5 + 3.7)
    # a loaded market with a book mid is marked at the mid instead
    b.infos = {"apd": pm.MarketInfo("apd", "apd", "q", "Y2", "N2", 0.001, 5, 50, 4.5, 10, True, None)}
    assert b.equity(9.73, pos, {"apd": 0.2}) == pytest.approx(9.73 + 10.5 + 4.0)


def test_position_stop_rule():
    f = config_mod.position_stop_price
    assert f("off", 0.5) is None and f("", 0.5) is None
    assert f("5c", 0.40) == pytest.approx(0.35) and f("0.05", 0.40) == pytest.approx(0.35)
    assert f("30%", 0.20) == pytest.approx(0.14)
    with pytest.raises(ValueError):
        f("abc", 0.5)


def _held_bot(tmp_path, monkeypatch, rule, client):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 20.0)
    monkeypatch.setattr(bot_mod.Bot, "open_orders", lambda self, cid: [])
    cfg = live_cfg(tmp_path)
    cfg.position_stop = rule
    b = bot_mod.Bot(cfg)
    info = pm.MarketInfo("isr", "isr", "q", "Y1", "N1", 0.001, 5, 50, 4.5, 10, True, None)
    b.infos = {"isr": info}
    b.entry = {"N1": 0.30}
    return b


def test_position_stop_sells_at_market_when_the_bid_falls_through(tmp_path, monkeypatch):
    from rewards_bot.strategy import Book
    client = KillClient()
    b = _held_bot(tmp_path, monkeypatch, "5c", client)
    pos = {"N1": 20.0}
    # NO bid = 1 - YES ask = 0.27: only 3c under the 0.30 entry -> keep
    b.check_position_stops(pos, {"isr": Book(bids=[(0.70, 50)], asks=[(0.73, 50)])})
    assert client.sold == [] and pos["N1"] == 20.0
    # NO bid 0.24: 6c under -> sold at market, market sell-only for 30 min
    b.check_position_stops(pos, {"isr": Book(bids=[(0.74, 50)], asks=[(0.76, 50)])})
    assert client.sold == [("N1", None, 20.0, "SELL")] and pos["N1"] == 0.0
    assert b.pos_stop_until["isr"] > time.time() + 1700
    # the feed still shows the shares a moment later: no second sale
    b.check_position_stops({"N1": 20.0}, {"isr": Book(bids=[(0.80, 50)], asks=[(0.82, 50)])})
    assert len(client.sold) == 1


def test_position_stop_off_never_sells(tmp_path, monkeypatch):
    from rewards_bot.strategy import Book
    client = KillClient()
    b = _held_bot(tmp_path, monkeypatch, "", client)
    assert not b.cfg.position_stop       # step() skips the check entirely


def test_settings_applied_while_running(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 15.0)
    monkeypatch.setattr(pm, "wallet_positions", lambda w: [
        {"token_id": "N1", "condition_id": "isr", "size": 100.0, "value": 10.0, "price": 0.1,
         "outcome": "No", "slug": "isr", "redeemable": False}])
    b = bot_mod.Bot(live_cfg(tmp_path))
    assert not b.settings_pending()
    b.settings_file.write_text(json.dumps({"bankroll": "50", "stop_loss": "$3", "position_stop": "5c",
                                           "run_for_s": 3600, "back_ticks": 1}))
    assert b.settings_pending()
    b.check_live_settings()
    c = b.cfg
    assert (c.bankroll, c.reserve, c.max_market_usd, c.max_loss) == (50, 2, 12, 3)
    assert c.position_stop == "5c" and b.settings.max_market_usd == 12
    assert c.back_ticks == 1 and b.settings.back_ticks == 1
    assert 3590 < c.run_for_s - (time.time() - b.started_at) <= 3600
    assert not b.settings_pending()
    # whole balance = cash + positions now; a bad value is refused and nothing changes
    b.settings_file.write_text(json.dumps({"bankroll": "all", "stop_loss": "10%", "position_stop": "off"}))
    b.settings_mtime = None
    b.check_live_settings()
    assert c.bankroll == 25 and c.max_loss == 2.5 and c.position_stop == ""
    b.settings_file.write_text(json.dumps({"bankroll": "abc", "stop_loss": "10%"}))
    b.settings_mtime = None
    b.check_live_settings()
    assert c.bankroll == 25
    events = [json.loads(l)["event"] for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert events.count("settings_changed") == 2 and "settings_error" in events


def test_a_pick_the_bot_cannot_quote_is_replaced_at_once(tmp_path, monkeypatch):
    from rewards_bot.strategy import Book
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 20.0)
    monkeypatch.setattr(bot_mod.Bot, "open_orders", lambda self, cid: [])
    monkeypatch.setattr(bot_mod.Bot, "refresh_infos", lambda self: None)
    monkeypatch.setattr(bot_mod.Bot, "positions", lambda self: {})
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.39", "size": "100"}],
                                                     "asks": [{"price": "0.41", "size": "100"}]})
    cfg = live_cfg(tmp_path)
    cfg.auto_markets = True
    b = bot_mod.Bot(cfg)
    b.infos = {"h": pm.MarketInfo("h", "hormuz-22", "q", "Y", "N", 0.01, 5, 20, 6.5, 5.0, True, None)}
    b.picks = ["h"]
    b.last_scan = time.time()
    b.step()
    assert b.picks == [] and "h" in b.excluded and b.last_scan == 0.0


def test_hedge_sells_at_market_after_the_wait(tmp_path, monkeypatch):
    from rewards_bot.strategy import Book
    client = KillClient()
    b = _held_bot(tmp_path, monkeypatch, "", client)
    b.cfg.hedge_after_s = 180
    b.cfg.passive_exit_s = 0
    book = {"isr": Book(bids=[(0.70, 50)], asks=[(0.73, 50)])}       # NO bid 0.27
    pos = {"N1": 20.0}
    b.check_hedges(pos, book)                      # first seen: wait
    assert client.sold == [] and "N1" in b.held_since
    b.held_since["N1"] -= 179
    b.check_hedges(pos, book)
    assert client.sold == []
    b.held_since["N1"] -= 2                         # 3 min passed, still held: sell at market
    b.check_hedges(pos, book)
    assert client.sold == [("N1", None, 20.0, "SELL")] and pos["N1"] == 0.0
    assert b.pos_stop_until["isr"] > time.time() + 1700    # no buys there for 30 min
    b.check_hedges({}, book)                        # gone: forgotten
    assert "N1" not in b.held_since


def test_hedge_off(tmp_path, monkeypatch):
    from rewards_bot.strategy import Book
    client = KillClient()
    b = _held_bot(tmp_path, monkeypatch, "", client)
    b.cfg.hedge_after_s = 0
    b.held_since["N1"] = 0.0
    b.check_hedges({"N1": 20.0}, {"isr": Book(bids=[(0.70, 50)], asks=[(0.73, 50)])})
    assert client.sold == []
