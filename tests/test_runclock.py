"""Total run time for $/hour and ROI comes from the equity.csv rows the bot writes each cycle."""
import pytest

cp = pytest.importorskip("control_panel")


def iso(t):
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write(path, times, mode="w"):
    with open(path, mode) as f:
        if mode == "w":
            f.write("ts,cash,equity,pnl\n")
        for t in times:
            f.write(f"{iso(t)},100,100,0\n")


def test_runs_add_up_and_gaps_are_skipped(tmp_path):
    p = tmp_path / "equity.csv"
    t0 = 1_800_000_000
    write(p, [t0 + 20 * i for i in range(181)])                     # run 1: 3600 s
    clock = cp.RunClock(str(p))
    clock.update()
    assert clock.secs == 3600 and clock.runs == 1
    write(p, [t0 + 7200 + 20 * i for i in range(91)], mode="a")     # 1 h off, run 2: 1800 s
    clock.update()
    assert clock.secs == 5400 and clock.runs == 2 and clock.current_run() == 1800


def test_new_test_resets(tmp_path):
    p = tmp_path / "equity.csv"
    write(p, [1_800_000_000 + 20 * i for i in range(10)])
    clock = cp.RunClock(str(p))
    clock.update()
    p.unlink()
    clock.update()
    assert clock.secs == 0 and clock.runs == 0
