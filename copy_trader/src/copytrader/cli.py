import argparse

from . import api, backtest, discovery, execution


def main() -> None:
    p = argparse.ArgumentParser(prog="copytrader")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover"); d.add_argument("--limit", type=int, default=50)
    b = sub.add_parser("backtest"); b.add_argument("wallet")
    c = sub.add_parser("copy"); c.add_argument("--paper", action="store_true", default=True)
    a = p.parse_args()

    if a.cmd == "discover":
        for s in discovery.discover(a.limit):
            print(f"{s.wallet}  trades={s.n_trades}  vol=${s.volume:,.0f}  directional={s.directional_ratio:.2f}")
    elif a.cmd == "backtest":
        trades = api.trades(a.wallet)
        # TODO: fetch market resolutions; for now only redeemed/closed positions are known.
        res = backtest.run(a.wallet, trades, resolutions={})
        print(res, "PASS" if res.passes else "FAIL")
    elif a.cmd == "copy":
        execution.run(paper=a.paper)


if __name__ == "__main__":
    main()
