"""The offline QuantStats tearsheet of Top-40 V8 (plan Task 21, amended).

Teams run ``t8 eval`` in a jail with no network, and the kit writes a tearsheet on every
evaluation. So ``tearsheet`` must never touch the network, never print, and never raise for a valid
engine output. The render tests refuse every socket and assert that rendering never even asked for
one.

quantstats is imported at the top of this file, so the in-process render tests see a render and
nothing else, and they can demand that it asks for no socket at all. In production the kit and the
desk scripts import quantstats lazily, so a process's first render also pays the import. That
import pulls in urllib3 (through yfinance), which probes for IPv6 by creating one AF_INET6 socket
and shrugs if that is refused. ``test_a_cold_process_renders_with_every_socket_refused_from_the_
start`` pins that path in a fresh interpreter.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import warnings
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pytest
import quantstats

import crypto_trade.tournament.v8.tearsheet as tearsheet_module
from crypto_trade.tournament.v8.policy import POLICY
from crypto_trade.tournament.v8.tearsheet import daily_returns_from_prices, tearsheet

NAN = float("nan")
INF = float("inf")
# The two quantstats functions a render swaps out for its duration, as collection found them.
QUANTSTATS_METRICS = quantstats.reports.metrics
QUANTSTATS_CACHE_KEY = quantstats.utils._generate_cache_key


# --------------------------------------------------------------------------------------------------
# builders


def _days(start: str, values) -> pd.Series:
    index = pd.date_range(start, periods=len(values), freq="D", tz="UTC", unit="us", name="day")
    return pd.Series(np.asarray(values, dtype=float), index=index, name="return")


def _synthetic(
    start: str = "2021-04-05", days: int = 400, *, seed: int = 7, scale: float = 0.02
) -> pd.Series:
    rng = np.random.default_rng(seed)
    return _days(start, rng.normal(0.0005, scale, size=days))


def _reindexed(series: pd.Series, index: pd.Index) -> pd.Series:
    return pd.Series(series.to_numpy(), index=index, name=series.name)


def _stamps(*days: str | None) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(list(days)).tz_localize("UTC")


def _quietly(capfd, call):
    """Run ``call()``; assert it raised no warning and wrote nothing to stdout or stderr."""

    capfd.readouterr()  # drop whatever came before
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = call()
    assert [f"{w.category.__name__}: {w.message}" for w in caught] == []
    assert capfd.readouterr() == ("", "")
    return result


def _fact(page: str, name: str) -> str | None:
    found = re.search(rf"<tr><th>{re.escape(name)}</th><td>([^<]*)</td></tr>", page)
    return found.group(1) if found else None


def _day_rows(page: str) -> list[list[str]]:
    return [
        re.findall(r"<td>([^<]*)</td>", row)
        for row in re.findall(r"<tr>((?:<td>[^<]*</td>)+)</tr>", page)
    ]


# Six days: enough for quantstats (five), with a losing day, so every case below is drawable.
VALUES = [0.01, -0.02, 0.005, 0.012, -0.004, 0.003]
GOOD = _days("2021-04-05", VALUES)
DAYS = GOOD.index


def _on_days(values, **kwargs) -> pd.Series:
    return pd.Series(values, index=DAYS, **kwargs)


# One rule broken per case. Each one is refused as daily returns and again as a benchmark.
REFUSALS = [
    pytest.param(GOOD.to_frame(), "must be a pandas Series", id="dataframe"),
    pytest.param(VALUES, "must be a pandas Series", id="list"),
    pytest.param(_on_days([0, 1, 0, 1, 0, 1]), "must hold floats", id="integers"),
    pytest.param(_on_days([True, False] * 3), "must hold floats", id="booleans"),
    pytest.param(GOOD.astype(object), "must hold floats", id="objects"),
    pytest.param(_on_days([0.01, NAN, 0.0, 0.01, 0.0, 0.0]), "must be finite", id="nan"),
    pytest.param(_on_days([0.01, INF, 0.0, 0.01, 0.0, 0.0]), "must be finite", id="infinity"),
    pytest.param(
        _on_days([0.01, None, 0.0, 0.01, 0.0, 0.0], dtype="Float64"), "must be finite", id="na"
    ),
    pytest.param(GOOD.reset_index(drop=True), "DatetimeIndex", id="range-index"),
    pytest.param(_reindexed(GOOD, DAYS.tz_localize(None)), "naive", id="naive"),
    pytest.param(
        _reindexed(GOOD, pd.date_range("2021-04-05", periods=6, freq="D", tz="Asia/Tokyo")),
        "not Asia/Tokyo",
        id="tokyo",
    ),
    pytest.param(_reindexed(GOOD, DAYS + pd.Timedelta(hours=8)), "UTC midnights", id="intraday"),
    pytest.param(
        _reindexed(GOOD, _stamps("2021-04-05", None, *[f"2021-04-{d:02d}" for d in range(7, 11)])),
        "NaT",
        id="nat",
    ),
    pytest.param(
        _reindexed(
            GOOD,
            _stamps(
                "2021-04-05", "2021-04-06", "2021-04-06", "2021-04-07", "2021-04-08", "2021-04-09"
            ),
        ),
        "duplicate",
        id="duplicate",
    ),
    pytest.param(
        _reindexed(
            GOOD,
            _stamps(
                "2021-04-06", "2021-04-05", "2021-04-07", "2021-04-08", "2021-04-09", "2021-04-10"
            ),
        ),
        "increasing",
        id="unsorted",
    ),
]


@pytest.fixture
def no_network(monkeypatch) -> list[tuple]:
    """Refuse every socket for the rest of the test; returns the attempts, in order."""

    attempts: list[tuple] = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("the network is off in this test")

    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, refuse)
    return attempts


@pytest.fixture
def handed(monkeypatch) -> list[tuple[tuple, dict]]:
    """Stand in for ``quantstats.reports.html``: record each call and write a stub page."""

    calls: list[tuple[tuple, dict]] = []

    def record(*args, **kwargs):
        calls.append((args, kwargs))
        Path(kwargs["output"]).write_text("<html>stub</html>", encoding="utf-8")

    monkeypatch.setattr(quantstats.reports, "html", record)
    return calls


@pytest.fixture
def no_quantstats(monkeypatch) -> None:
    def called(*args, **kwargs):
        raise AssertionError("a plain page must not call quantstats")

    monkeypatch.setattr(quantstats.reports, "html", called)


# --------------------------------------------------------------------------------------------------
# the quantstats page


def test_writes_an_offline_page_with_every_socket_refused(tmp_path, no_network):
    out = tmp_path / "runs" / "7" / "tearsheet.html"

    assert tearsheet(_synthetic(), title="team-03 <IS 1x> & co", out=out) == out

    page = out.read_text(encoding="utf-8")
    assert no_network == []  # rendering never asked for a socket
    assert page.count("<svg") >= 10  # the charts are inline, glyphs and all...
    assert "<use xlink:href=" in page
    # ...and nothing points off the machine: no favicon, no link, no SVG namespace or DTD URL
    assert re.findall(r"https?://", page) == []
    assert re.findall(r"""(?:src|href)\s*=\s*["']?//""", page) == []
    assert "Generated by QuantStats (v." in page
    assert "team-03 &lt;IS 1x&gt; &amp; co" in page
    assert "<IS 1x>" not in page
    assert POLICY.scoring.annualisation_days == 365
    assert f"Periods/Year: {POLICY.scoring.annualisation_days}" in page
    assert [path.name for path in out.parent.iterdir()] == ["tearsheet.html"]


def test_a_benchmark_is_inner_joined_and_no_shared_day_is_trimmed(tmp_path, no_network):
    daily = _synthetic("2021-04-05", 100)  # 2021-04-05 .. 2021-07-13
    daily.iloc[:40] = 0.0  # the strategy sat in cash for its first 40 days
    # 2021-03-01 .. 2021-06-23: the two share 80 days, the strategy's first 40 of them in cash
    benchmark = _synthetic("2021-03-01", 115, seed=11, scale=0.035).rename("BTCUSDT")
    daily_before, benchmark_before = daily.copy(), benchmark.copy()
    out = tmp_path / "vs-btc.html"

    assert tearsheet(daily, title="vs BTC", out=out, benchmark=benchmark) == out

    page = out.read_text(encoding="utf-8")
    assert no_network == []
    # The page and its metrics table both span every shared day. Left to its own date matching,
    # quantstats would start both at the strategy's first non-zero day, 2021-05-15, and the
    # strategy would show 100% time in market.
    assert " 5 Apr, 2021 - 23 Jun, 2021" in page
    assert "<tr><td>Time in Market</td><td>100.0%</td><td>50.0%</td></tr>" in page
    assert "Benchmark: BTCUSDT" in page
    assert "Shared days: 80 of 100" in page  # the header says the benchmark ended early
    assert "EOY Returns vs Benchmark" in page
    pd.testing.assert_series_equal(daily, daily_before)
    pd.testing.assert_series_equal(benchmark, benchmark_before)


LATE_START = _days("2024-04-01", [0.0] * 58 + [0.012, -0.007])  # in cash until its last 2 days

SILENT = [
    pytest.param(_synthetic(days=200), None, id="no-benchmark"),
    pytest.param(_synthetic(days=200), _synthetic(days=200, seed=3, scale=0.03), id="benchmark"),
    # the shortest series quantstats draws
    pytest.param(
        GOOD.iloc[:5], _days("2021-04-05", [0.02, 0.01, -0.03, 0.015, -0.01]), id="5-days"
    ),
    # quantstats' own trimming would have left two days to compute its statistics from
    pytest.param(LATE_START, _synthetic("2024-04-01", 60, seed=5, scale=0.03), id="late-start"),
    # numpy would warn about the statistics of a book with no losing day, or with one trading day
    pytest.param(_days("2021-04-05", np.linspace(0.001, 0.01, 30)), None, id="no-losing-day"),
    pytest.param(_days("2021-04-05", [0.0] * 29 + [0.01]), None, id="one-trading-day"),
]


@pytest.mark.parametrize("daily, benchmark", SILENT)
def test_a_render_raises_no_warning_and_prints_nothing(
    tmp_path, capfd, caplog, no_network, daily, benchmark
):
    out = tmp_path / "t.html"

    with caplog.at_level(logging.WARNING):
        _quietly(capfd, lambda: tearsheet(daily, title="x", out=out, benchmark=benchmark))

    assert [record.getMessage() for record in caplog.records] == []
    assert no_network == []
    assert out.read_text(encoding="utf-8").count("<svg") >= 10  # a quantstats page, not a plain one


def test_draws_on_agg_and_hands_everything_back_as_it_found_it(tmp_path, monkeypatch, caplog):
    previous = matplotlib.get_backend(auto_select=False)
    plt.switch_backend("svg")  # a backend the caller chose, and not Agg
    mine = plt.figure()
    font_log = logging.getLogger("matplotlib.font_manager")
    filters = list(font_log.filters)
    warning_filters = list(warnings.filters)
    numpy_errors = np.geterr()
    drawn_on: list[str] = []
    real = quantstats.reports.html

    def spy(*args, **kwargs):
        drawn_on.append(matplotlib.get_backend())
        font_log.warning("findfont: Font family 'Nonesuch' not found.")  # not the Arial notice
        return real(*args, **kwargs)

    monkeypatch.setattr(quantstats.reports, "html", spy)
    try:
        with caplog.at_level(logging.WARNING, logger="matplotlib.font_manager"):
            tearsheet(_synthetic(days=200), title="x", out=tmp_path / "t.html")

        assert drawn_on == ["agg"]
        assert matplotlib.get_backend(auto_select=False) == "svg"
        assert plt.get_fignums() == [mine.number]  # the caller's figure, and none of ours
        assert font_log.filters == filters
        assert warnings.filters == warning_filters
        assert np.geterr() == numpy_errors
        # what quantstats had before any test drew: a leak in an earlier test is caught here too
        assert quantstats.reports.metrics is QUANTSTATS_METRICS
        assert quantstats.utils._generate_cache_key is QUANTSTATS_CACHE_KEY
        # quantstats names Arial on every label, and where Arial is missing that is no news to the
        # caller; any other font notice still gets through
        assert [r.getMessage() for r in caplog.records if "findfont" in r.getMessage()] == [
            "findfont: Font family 'Nonesuch' not found."
        ]
    finally:
        plt.close(mine)
        plt.switch_backend(previous or "agg")


def test_one_series_renders_without_and_then_with_a_benchmark(tmp_path, capfd, no_network):
    # quantstats' prepared-returns cache took the series for a one-column DataFrame it had cached
    # on the first render, and the second render failed
    daily = _synthetic("2022-01-03", 120, seed=21)
    benchmark = _synthetic("2022-01-03", 120, seed=22, scale=0.03)

    _quietly(capfd, lambda: tearsheet(daily, title="alone", out=tmp_path / "alone.html"))
    _quietly(
        capfd,
        lambda: tearsheet(daily, title="vs", out=tmp_path / "vs.html", benchmark=benchmark),
    )

    page = (tmp_path / "vs.html").read_text(encoding="utf-8")
    assert "EOY Returns vs Benchmark" in page
    assert "Shared days" not in page  # the benchmark covers every day
    assert no_network == []


COLD_PROCESS = """
import json, sys

events = []


def refuse(name, args):
    if name.startswith("socket."):
        events.append([name, int(args[1]) if name == "socket.__new__" else None])
        raise OSError(f"the network is off: {name}")


sys.addaudithook(refuse)  # before numpy, pandas, matplotlib or quantstats is imported

import numpy as np
import pandas as pd

from crypto_trade.tournament.v8.tearsheet import tearsheet

assert "quantstats" not in sys.modules
days = pd.date_range("2021-04-05", periods=60, freq="D", tz="UTC", unit="us")
tearsheet(pd.Series(np.random.default_rng(3).normal(0.001, 0.02, 60), index=days), title="cold",
          out=sys.argv[1])
print(json.dumps(events))
"""


@pytest.mark.parametrize("no_home", [False, True])
def test_a_cold_process_renders_with_every_socket_refused_from_the_start(tmp_path, no_home):
    out = tmp_path / "cold.html"
    prefix = ""
    if no_home:
        prefix = (
            "import os\nfrom pathlib import Path\n"
            "os.environ.pop('MPLCONFIGDIR', None)\n"
            "def unavailable(cls):\n    raise RuntimeError('no passwd entry or home')\n"
            "Path.home = classmethod(unavailable)\n"
        )

    done = subprocess.run(
        [sys.executable, "-c", prefix + COLD_PROCESS, str(out)],
        capture_output=True, text=True, check=True,
    )

    # quantstats' first import pulls in urllib3, which probes for IPv6 with one AF_INET6 socket and
    # shrugs when it is refused; nothing ever connects or resolves a name
    assert json.loads(done.stdout) in ([], [["socket.__new__", int(socket.AF_INET6)]])
    assert done.stderr == ""
    assert out.read_text(encoding="utf-8").count("<svg") >= 10
    assert not list(tmp_path.glob(".t8-plot-*"))


def test_a_render_holds_the_render_lock_and_the_lock_is_re_entrant(tmp_path, monkeypatch):
    lock = tearsheet_module._RENDER_LOCK
    held: list[tuple[bool, bool]] = []

    def try_elsewhere(grabbed: list[bool]) -> None:
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        grabbed.append(got)

    def spy(*args, **kwargs):
        grabbed: list[bool] = []
        thread = threading.Thread(target=try_elsewhere, args=(grabbed,))
        thread.start()
        thread.join()
        again = lock.acquire(blocking=False)  # the rendering thread itself: a nested render
        if again:
            lock.release()
        held.append((grabbed[0], again))
        Path(kwargs["output"]).write_text("<html>stub</html>", encoding="utf-8")

    monkeypatch.setattr(quantstats.reports, "html", spy)

    tearsheet(GOOD, title="x", out=tmp_path / "t.html")

    assert held == [(False, True)]  # no other thread may render meanwhile; this one still may
    assert lock.acquire(blocking=False)  # and the lock is free once the render is done
    lock.release()


def test_importing_the_module_loads_no_plotting_stack():
    # The kit imports this module for every command; only a render needs quantstats and pyplot.
    code = (
        "import sys, crypto_trade.tournament.v8.tearsheet\n"
        "print(sorted(m for m in ('matplotlib', 'quantstats') if m in sys.modules))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_offline_strips_every_reference_off_the_machine():
    quantstats_page = (
        "<head>\n"
        '    <link rel="shortcut icon" href="https://qtpylib.io/favicon.ico" type="image/x-icon">\n'
        "    <style>body{color:#000}</style>\n"
        "</head>\n"
        '<h4>RF: 0.0% | Generated by <a href="http://quantstats.io" target="quantstats">'
        "QuantStats</a> (v. 0.0.81)</h4>\n"
        '<div><?xml version="1.0" encoding="utf-8" standalone="no"?>\n'
        '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN"\n'
        '  "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n'
        '<svg xmlns:xlink="http://www.w3.org/1999/xlink" width="576pt" viewBox="0 0 576 360" '
        'xmlns="http://www.w3.org/2000/svg" version="1.1">\n'
        " <metadata>\n"
        '  <rdf:RDF xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        "   <dc:title>Matplotlib v3.10.8, https://matplotlib.org/</dc:title>\n"
        "  </rdf:RDF>\n"
        " </metadata>\n"
        ' <defs><path id="g1" d="M 0 0"/></defs>\n'
        ' <use xlink:href="#g1" x="1"/>\n'
        "</svg>\n"
        "</div>"
    )

    assert tearsheet_module._offline(quantstats_page) == (
        "<head>\n"
        "    <style>body{color:#000}</style>\n"
        "</head>\n"
        "<h4>RF: 0.0% | Generated by QuantStats (v. 0.0.81)</h4>\n"
        '<div><svg width="576pt" viewBox="0 0 576 360" version="1.1">\n'
        ' <defs><path id="g1" d="M 0 0"/></defs>\n'
        ' <use xlink:href="#g1" x="1"/>\n'
        "</svg>\n"
        "</div>"
    )


# --------------------------------------------------------------------------------------------------
# what quantstats is handed, and where the page lands


def test_quantstats_gets_naive_copies_of_the_shared_days(tmp_path, handed):
    benchmark = _days("2021-04-06", [0.03, -0.01, 0.02, 0.01, -0.02, 0.04]).rename("BTCUSDT")

    tearsheet(GOOD, title="x", out=tmp_path / "t.html", benchmark=benchmark)

    ((args, kwargs),) = handed
    returns, reference = args[0], kwargs["benchmark"]
    shared = list(pd.date_range("2021-04-06", "2021-04-10", freq="D"))  # five days: enough
    assert returns.index.tz is None and reference.index.tz is None
    assert list(returns.index) == shared and list(reference.index) == shared
    assert returns.tolist() == VALUES[1:]
    assert reference.tolist() == [0.03, -0.01, 0.02, 0.01, -0.02]
    assert kwargs["periods_per_year"] == 365 and kwargs["match_dates"] is False
    assert kwargs["parameters"] == {"Shared days": "5 of 6"}


@pytest.mark.parametrize(
    "name, label",
    [
        ("BTCUSDT", "BTCUSDT"),
        ("BTCUSDT@20240101 buy-and-hold v1.0_x", "BTCUSDT@20240101 buy-and-hold v1.0_x"),
        ("x" * 40, "x" * 40),
        ("x" * 41, "Benchmark"),
        ("BTCUSDT buy & hold", "Benchmark"),
        ("<img src=//x>", "Benchmark"),
        ("BTC\nUSDT", "Benchmark"),
        (None, "Benchmark"),
        ("", "Benchmark"),
        (7, "Benchmark"),
    ],
)
def test_the_benchmark_is_labelled_by_its_name_only_when_it_is_plain(tmp_path, handed, name, label):
    benchmark = pd.Series(GOOD.to_numpy()[::-1], index=DAYS, name=name)

    tearsheet(GOOD, title="x", out=tmp_path / "t.html", benchmark=benchmark)

    ((_, kwargs),) = handed
    assert kwargs["benchmark_title"] == label
    assert "parameters" not in kwargs  # every day shared: nothing to say


def test_a_relative_out_lands_under_the_cwd_and_quantstats_gets_an_absolute_path(
    tmp_path, monkeypatch, handed
):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    out = Path("runs") / "t.html"

    assert tearsheet(GOOD, title="x", out=out) == out

    ((_, kwargs),) = handed
    output = Path(kwargs["output"])
    assert output.is_absolute()
    assert output.parent.resolve() == (work / "runs").resolve()
    assert (work / "runs" / "t.html").read_text(encoding="utf-8") == "<html>stub</html>"
    assert sorted(p.relative_to(work).as_posix() for p in work.rglob("*")) == [
        "runs",
        "runs/t.html",
    ]


@pytest.mark.parametrize("days", [6, 2], ids=["quantstats-page", "plain-page"])
def test_the_page_is_synced_then_renamed_then_its_directory_synced(
    tmp_path, monkeypatch, handed, days
):
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(descriptor):
        kind = "directory" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file"
        events.append(f"fsync {kind}")
        real_fsync(descriptor)

    def replace(source, target):
        events.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)

    tearsheet(GOOD.iloc[:days], title="x", out=tmp_path / "t.html")

    assert events == ["fsync file", "replace", "fsync directory"]
    assert len(handed) == (1 if days == 6 else 0)


@pytest.mark.parametrize("before", [None, "<html>last week's page</html>"], ids=["new", "old"])
def test_a_render_that_fails_midway_leaves_out_as_it_was(tmp_path, monkeypatch, before):
    out = tmp_path / "t.html"
    if before is not None:
        out.write_text(before, encoding="utf-8")
    figures = plt.get_fignums()

    def crash(*args, **kwargs):
        plt.figure()  # a chart under way
        Path(kwargs["output"]).write_text("<html><body>half a pa", encoding="utf-8")
        raise RuntimeError("quantstats fell over")

    monkeypatch.setattr(quantstats.reports, "html", crash)

    with pytest.raises(RuntimeError, match="fell over"):
        tearsheet(GOOD, title="x", out=out)

    assert [path.name for path in tmp_path.iterdir()] == ([] if before is None else ["t.html"])
    if before is not None:
        assert out.read_text(encoding="utf-8") == before
    assert plt.get_fignums() == figures


# --------------------------------------------------------------------------------------------------
# the plain page: degenerate series never raise and never print

RUIN = _days("2021-04-05", [0.01, -0.02, 0.03, -1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
PLAIN = [
    pytest.param(
        GOOD.iloc[:0],
        "too short: 0 days; a full tearsheet needs at least 5",
        "none",
        "+0.00%",
        id="no-day",
    ),
    pytest.param(
        GOOD.iloc[:1],
        "too short: 1 day; a full tearsheet needs at least 5",
        "2021-04-05 to 2021-04-05",
        "+1.00%",
        id="one-day",
    ),
    pytest.param(
        GOOD.iloc[:2],
        "too short: 2 days; a full tearsheet needs at least 5",
        "2021-04-05 to 2021-04-06",
        "-1.02%",
        id="two-days",
    ),
    pytest.param(
        GOOD.iloc[:4],
        "too short: 4 days; a full tearsheet needs at least 5",
        "2021-04-05 to 2021-04-08",
        "+0.67%",
        id="four-days",
    ),
    pytest.param(
        _days("2021-04-05", [0.0] * 60),
        "no variance: the daily returns are constant",
        "2021-04-05 to 2021-06-03",
        "+0.00%",
        id="all-cash",
    ),
    # a constant series' float deviation is 1.5e-17, not 0
    pytest.param(
        _days("2021-04-05", [0.1] * 7),
        "no variance: the daily returns are constant",
        "2021-04-05 to 2021-04-11",
        "+94.87%",
        id="constant",
    ),
    pytest.param(RUIN, "ruin on 2021-04-08", "2021-04-05 to 2021-04-14", "-100.00%", id="ruin"),
    # no negative day and a day above +100%: quantstats would chart these as prices' changes
    pytest.param(
        _on_days([0.5, 1.5, 0.2, 0.1, 0.3, 0.05]),
        "returns quantstats would misread as prices",
        "2021-04-05 to 2021-04-10",
        "+575.68%",
        id="price-like",
    ),
    # quantstats' own test is max >= 1: a day of exactly +100% already makes it read prices
    pytest.param(
        _on_days([0.5, 1.0, 0.2, 0.1, 0.3, 0.05]),
        "returns quantstats would misread as prices",
        "2021-04-05 to 2021-04-10",
        "+440.54%",
        id="price-like-at-100%",
    ),
    # the same, but too short first
    pytest.param(
        _days("2021-04-05", [0.5, 1.5, 0.2]),
        "too short: 3 days; a full tearsheet needs at least 5",
        "2021-04-05 to 2021-04-07",
        "+350.00%",
        id="short-price-like",
    ),
]


@pytest.mark.parametrize("daily, why, span, cumulative", PLAIN)
def test_a_degenerate_series_gets_a_plain_page_quietly(
    tmp_path, capfd, no_quantstats, daily, why, span, cumulative
):
    out = tmp_path / "runs" / "t.html"

    assert _quietly(capfd, lambda: tearsheet(daily, title="desk-1 <paper> & co", out=out)) == out

    page = out.read_text(encoding="utf-8")
    assert "<title>desk-1 &lt;paper&gt; &amp; co</title>" in page
    assert "<h1>desk-1 &lt;paper&gt; &amp; co</h1>" in page
    assert f"<p>No full tearsheet: {why}.</p>" in page
    assert _fact(page, "Days") == span
    assert _fact(page, "Day count") == str(len(daily))
    assert _fact(page, "Cumulative return") == cumulative
    expected_rows = (
        [[f"{day:%Y-%m-%d}", f"{value:+.4%}"] for day, value in daily.items()]
        if len(daily) <= 31
        else []
    )
    assert _day_rows(page) == expected_rows
    assert re.findall(r"(?:https?:)?//|<script|<link", page) == []
    assert [path.name for path in out.parent.iterdir()] == ["t.html"]


@pytest.mark.parametrize("days, listed", [(31, True), (32, False)])
def test_a_plain_page_lists_its_days_up_to_31(tmp_path, no_quantstats, days, listed):
    daily = _days("2021-04-05", [0.001] * (days - 1) + [-1.0])

    tearsheet(daily, title="x", out=tmp_path / "t.html")

    page = (tmp_path / "t.html").read_text(encoding="utf-8")
    assert len(_day_rows(page)) == (days if listed else 0)
    assert _fact(page, "Day count") == str(days)


PAIRINGS = [
    pytest.param(
        _days("2022-01-03", [0.01, 0.02, -0.01, 0.03, -0.02, 0.01]),
        "too short: 0 days shared with the benchmark (daily returns have 6); a full tearsheet "
        "needs at least 5",
        "none",
        id="no-shared-day",
    ),
    pytest.param(
        _days("2021-04-08", [0.02, -0.01, 0.03, 0.01]),
        "too short: 3 days shared with the benchmark (daily returns have 6); a full tearsheet "
        "needs at least 5",
        "2021-04-08 to 2021-04-10",
        id="three-shared-days",
    ),
    pytest.param(
        _on_days([0.0] * 6),
        "no variance: the benchmark's returns are constant",  # quantstats would warn, 8 times
        "2021-04-05 to 2021-04-10",
        id="flat-benchmark",
    ),
    pytest.param(
        _on_days([0.5, 1.5, 0.2, 0.1, 0.3, 0.05]),
        "benchmark returns quantstats would misread as prices",
        "2021-04-05 to 2021-04-10",
        id="price-like-benchmark",
    ),
    pytest.param(
        _on_days([0.5, 1.0, 0.2, 0.1, 0.3, 0.05]),
        "benchmark returns quantstats would misread as prices",
        "2021-04-05 to 2021-04-10",
        id="price-like-benchmark-at-100%",
    ),
]


@pytest.mark.parametrize("benchmark, why, span", PAIRINGS)
def test_a_degenerate_pairing_with_the_benchmark_gets_a_plain_page_quietly(
    tmp_path, capfd, no_quantstats, benchmark, why, span
):
    out = tmp_path / "t.html"
    named = benchmark.rename("BTCUSDT")

    _quietly(capfd, lambda: tearsheet(GOOD, title="x", out=out, benchmark=named))

    page = out.read_text(encoding="utf-8")
    assert f"<p>No full tearsheet: {why}.</p>" in page
    assert _fact(page, "Days") == span
    shared = named.index.intersection(DAYS)
    cumulative = float(np.prod(1.0 + named.loc[shared].to_numpy())) - 1.0
    assert _fact(page, "BTCUSDT cumulative return") == f"{cumulative:+.2%}"
    assert len(_day_rows(page)) == len(shared)
    if len(shared):
        assert "<tr><th>Day</th><th>Return</th><th>BTCUSDT</th></tr>" in page


def test_two_days_fully_covered_by_the_benchmark_say_so_without_a_count_of_daily_days(
    tmp_path, no_quantstats
):
    tearsheet(GOOD.iloc[:2], title="x", out=tmp_path / "t.html", benchmark=GOOD.rename("BTC"))

    page = (tmp_path / "t.html").read_text(encoding="utf-8")
    why = "too short: 2 days shared with the benchmark; a full tearsheet needs at least 5"
    assert f"<p>No full tearsheet: {why}.</p>" in page
    assert _day_rows(page) == [
        ["2021-04-05", "+1.0000%", "+1.0000%"],
        ["2021-04-06", "-2.0000%", "-2.0000%"],
    ]


@pytest.mark.parametrize("benchmark_days, shown", [(200, False), (320, True)])
def test_a_ruin_gets_the_ruin_page_even_after_the_benchmark_ends(
    tmp_path, capfd, no_quantstats, benchmark_days, shown
):
    trading = np.random.default_rng(31).normal(0.0005, 0.02, 250).tolist()
    daily = _days("2021-04-05", trading + [-1.0] + [0.0] * 49)  # 300 days, ruined on day 250
    benchmark = _synthetic("2021-04-05", benchmark_days, seed=32, scale=0.03).rename("BTCUSDT")
    out = tmp_path / "t.html"

    _quietly(capfd, lambda: tearsheet(daily, title="x", out=out, benchmark=benchmark))

    page = out.read_text(encoding="utf-8")
    assert f"<p>No full tearsheet: ruin on {daily.index[250]:%Y-%m-%d}.</p>" in page
    assert _fact(page, "Days") == f"2021-04-05 to {daily.index[-1]:%Y-%m-%d}"  # the whole run
    assert _fact(page, "Day count") == "300"
    assert _fact(page, "Cumulative return") == "-100.00%"
    # the benchmark is shown only when it covers the whole run the page shows
    assert (_fact(page, "BTCUSDT cumulative return") is not None) is shown


# --------------------------------------------------------------------------------------------------
# refusals: malformed input; nothing is written, not even the directory


@pytest.mark.parametrize("series, why", REFUSALS)
def test_refuses_daily_returns_that_break_a_rule(tmp_path, series, why):
    with pytest.raises(ValueError, match=why) as refused:
        tearsheet(series, title="x", out=tmp_path / "runs" / "t.html")

    assert str(refused.value).startswith("daily returns")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("series, why", REFUSALS)
def test_refuses_a_benchmark_that_breaks_a_rule(tmp_path, series, why):
    with pytest.raises(ValueError, match=why) as refused:
        tearsheet(GOOD, title="x", out=tmp_path / "runs" / "t.html", benchmark=series)

    assert str(refused.value).startswith("the benchmark")
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------------------------------
# daily_returns_from_prices: the benchmark on the engine's days (ruling R-BENCHMARK-HELPER)


def test_returns_from_day_start_prices_are_indexed_by_the_day_they_start():
    opens = _days("2024-01-01", [100.0, 110.0, 99.0, 99.0]).rename("BTCUSDT")  # 00:00 UTC opens

    returns = daily_returns_from_prices(opens)

    days = pd.DatetimeIndex(["2024-01-01", "2024-01-02", "2024-01-03"]).tz_localize("UTC")
    assert returns.index.equals(days.as_unit("us").rename("day"))
    assert str(returns.index.dtype) == "datetime64[us, UTC]"
    assert returns.index.name == "day"  # as the engine names it (Index.equals ignores names)
    assert returns.tolist() == pytest.approx([0.1, -0.1, 0.0])
    assert returns.name == "BTCUSDT" and returns.dtype == np.float64


def test_returns_from_prices_take_any_unit_and_any_length():
    nanoseconds = pd.date_range("2024-01-01", periods=3, freq="D", tz="UTC", unit="ns")

    returns = daily_returns_from_prices(pd.Series([1.0, 2.0, 3.0], index=nanoseconds))

    assert str(returns.index.dtype) == "datetime64[us, UTC]"
    assert nanoseconds.name is None and returns.index.name == "day"
    assert returns.tolist() == pytest.approx([1.0, 0.5])
    for opens in (GOOD.iloc[:0] + 1.0, GOOD.iloc[:1] + 1.0):
        nothing = daily_returns_from_prices(opens)
        assert nothing.empty and str(nothing.index.dtype) == "datetime64[us, UTC]"


def test_returns_from_prices_line_up_with_the_run_as_a_benchmark(tmp_path, handed):
    opens = _days("2021-04-05", [100.0, 101.0, 99.0, 102.0, 104.0, 103.0, 105.0])  # GOOD's + 1

    tearsheet(GOOD, title="x", out=tmp_path / "t.html", benchmark=daily_returns_from_prices(opens))

    ((args, kwargs),) = handed
    assert (
        list(kwargs["benchmark"].index) == list(args[0].index) == list(GOOD.index.tz_localize(None))
    )
    assert "parameters" not in kwargs  # every day of the run has its benchmark return


@pytest.mark.parametrize(
    "opens, why",
    [
        pytest.param(_days("2024-01-01", [100.0, 0.0, 99.0]), "positive", id="zero"),
        pytest.param(_days("2024-01-01", [100.0, -5.0, 99.0]), "positive", id="negative"),
        pytest.param(_days("2024-01-01", [100.0, NAN, 99.0]), "finite", id="nan"),
        pytest.param(
            _reindexed(
                _days("2024-01-01", [100.0, 101.0, 102.0]),
                _stamps("2024-01-01", "2024-01-02", "2024-01-04"),
            ),
            "consecutive days: 2024-01-03 is missing",
            id="gap",
        ),
        pytest.param(
            _reindexed(_days("2024-01-01", [100.0, 101.0]), _stamps("2024-01-01", "2024-01-01")),
            "duplicate",
            id="duplicate",
        ),
        pytest.param(
            _reindexed(
                _days("2024-01-01", [100.0, 101.0]),
                pd.DatetimeIndex(["2024-01-01", "2024-01-02"]),
            ),
            "naive",
            id="naive",
        ),
        pytest.param(
            _reindexed(
                _days("2024-01-01", [100.0, 101.0]),
                _stamps("2024-01-01 01:00", "2024-01-02 01:00"),
            ),
            "UTC midnights",
            id="01h-opens",
        ),
        pytest.param([100.0, 101.0], "pandas Series", id="list"),
    ],
)
def test_returns_from_prices_refuse_malformed_prices(opens, why):
    with pytest.raises(ValueError, match=why) as refused:
        daily_returns_from_prices(opens)

    assert str(refused.value).startswith("prices")
