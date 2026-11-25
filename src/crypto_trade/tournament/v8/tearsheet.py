"""Top-40 V8 tearsheets: a QuantStats HTML report of daily returns, made offline (plan Task 21).

The kit's ``eval`` writes one per run inside a jail with no network, and the organizer writes them
for scorecards and paper desks. So making one never touches the network, and a valid engine output
never makes ``tearsheet`` raise or print anything. quantstats is handed return series only, never a
ticker, because a ticker is what makes it download. The page it writes is then stripped of
everything that points off the machine: the favicon ``<link>`` (the one thing a browser would
fetch), the link to quantstats.io (its text stays), and the XML prologue, metadata and namespace
URIs that matplotlib writes into each inline SVG for standalone files. An HTML parser places inline
``<svg>`` in the SVG namespace by itself.

Conventions, fixed here once:

- Daily returns are the engine's: simple returns indexed by UTC midnight. Malformed input is refused
  with ``ValueError`` before anything is written: not a float Series, a value that is not finite, an
  index that is not tz-aware UTC midnights, NaT, a duplicate day, days out of order.
- Crypto trades every day, so a year is ``POLICY.scoring.annualisation_days`` (365) periods.
- quantstats gets tz-naive copies (UTC wall time), because it mishandles tz-aware indexes.
- A benchmark is inner-joined to the daily returns, and quantstats is told not to trim the pair any
  further. Left to itself, it starts at the later of the two first non-zero days, in the page and
  again in its metrics table (see ``_workarounds``). That would cut the weeks a strategy sat in
  cash out of its own Sharpe, unlike the scorecard. When the join drops days of the run, the
  page's header says so ("Shared days: N of M"). Build a benchmark with
  ``daily_returns_from_prices`` and it lines up with the engine's days.
- A degenerate series gets a plain page instead of a quantstats one. Degenerate means:
  - a ruin (a return of -100% or worse) anywhere in the run, checked before the join, so a
    benchmark that ends early cannot hide it;
  - fewer than ``_MIN_DAYS`` days;
  - no variance in the returns (an all-cash book) or in the benchmark (which quantstats would
    fill with warnings);
  - returns quantstats would misread as prices: no negative day and a day of +100% or more,
    which it would chart as their percent changes.

  The plain page gives the title, the days, the day count, the cumulative return, the reason, and
  the days themselves when there are at most ``_TABLE_DAYS``.
- The title is HTML-escaped: quantstats pastes it into the page as markup, and a title may carry a
  team's run label. A benchmark's name labels it only if it is plain (``_LABEL``: letters, digits,
  ``@._ -``, at most 40), because quantstats prints it unescaped; any other name reads "Benchmark".

quantstats draws through pyplot. Ruling R-TEARSHEET-MPL: matplotlib, and seaborn through quantstats,
is imported only here, lazily, so importing this module stays cheap.

- ``tearsheet`` draws on Agg, closes every figure it opened, and hands pyplot back the backend the
  caller had chosen. A process that had not chosen one yet keeps Agg: matplotlib has no way back to
  "not chosen", and Agg is what a headless process picks anyway.
- What quantstats changes when it is imported (its seaborn theme, some 30 rcParams) stays as
  quantstats leaves it.
- While it draws, ``tearsheet`` silences exactly three known noises, each only for the duration of
  the call:
  - seaborn's ``vert`` PendingDeprecationWarning, raised by quantstats' distribution chart;
  - numpy's divide and invalid floating-point warnings, from the statistics of a series with no
    losing day and the like;
  - matplotlib's "Arial not found" notice, logged once per label because quantstats names Arial on
    every label.
- All of that is process-wide state, so renders are serialised within a process
  (``_RENDER_LOCK``, re-entrant). Plain pages never take the lock.

The page is written to a partial file beside ``out``, synced, and renamed over ``out``. A failed
render leaves ``out`` as it was, and no reader ever sees half a page.
"""

from __future__ import annotations

import contextlib
import functools
import html
import logging
import os
import re
import tempfile
import threading
import warnings
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import numpy as np
import pandas as pd
from pandas.api.types import is_float_dtype

from crypto_trade.tournament.v8.policy import POLICY

_DAYS = POLICY.scoring.annualisation_days
# Presentation, not policy: when quantstats is worth calling, and how much a plain page lists.
_MIN_DAYS = 5
_TABLE_DAYS = 31
_NO_VARIANCE = 1e-15  # numerical: metrics' "no dispersion" floor, so the two always agree
_ARIAL_NOTICE = "findfont: Font family 'Arial' not found."  # matplotlib.font_manager's wording
_VERT_NOTICE = r"vert: bool will be deprecated"  # matplotlib, about seaborn's boxplot call
_LABEL = re.compile(r"[A-Za-z0-9@._ -]{1,40}")  # a benchmark name quantstats may print as is
# Renders swap process-wide state (pyplot's backend, warning filters, two quantstats functions),
# so they are serialised within a process. Re-entrant: a render inside a render still works.
_RENDER_LOCK = threading.RLock()

# What strips quantstats' page of references off the machine (see the module docstring).
_EXTERNAL = r"[\"']?(?:https?:)?//"
_FETCHED_LINK = re.compile(rf"[ \t]*<link\b[^>]*?\bhref\s*=\s*{_EXTERNAL}[^>]*>[ \t]*\n?", re.I)
_LINKED_TEXT = re.compile(rf"<a\b[^>]*?\bhref\s*=\s*{_EXTERNAL}[^>]*>(.*?)</a>", re.I | re.S)
_SVG_PROLOGUE = re.compile(r"<\?xml\b[^>]*\?>\s*|<!DOCTYPE\s+svg\b[^>]*>\s*", re.I)
_SVG_METADATA = re.compile(r"[ \t]*<metadata>.*?</metadata>[ \t]*\n?", re.S)
_SVG_NAMESPACE = re.compile(r"\s+xmlns(?::[\w-]+)?=\"http://www\.w3\.org/[^\"]*\"")

_PLAIN_STYLE = (
    "body{margin:30px;font:14px/1.5 Arial,Helvetica,sans-serif;color:#222;background:#fff}"
    "h1{font-size:22px;font-weight:400;margin:0 0 8px}p{margin:0 0 20px;color:#555}"
    "table{border-collapse:collapse;margin:0 0 24px}th,td{padding:3px 16px 3px 0;text-align:right}"
    "th:first-child,td:first-child{text-align:left}thead th{border-bottom:1px solid #ccc}"
)


def tearsheet(
    daily: pd.Series, *, title: str, out: Path, benchmark: pd.Series | None = None
) -> Path:
    """Write the tearsheet of ``daily`` to ``out`` and return ``out``.

    ``daily`` and ``benchmark``, when given, must each be a Series of finite float returns on
    strictly increasing UTC midnights (an empty one included). A benchmark is inner-joined to
    ``daily``. A degenerate series gets a plain page (see the module docstring); only malformed
    input raises ``ValueError``, before any file or directory is made. The parents of ``out`` are
    created, and a relative ``out`` is taken from the current directory at the call.
    """

    full = _checked(daily, "daily returns")
    returns, reference = full, None
    if benchmark is not None:
        returns, reference = _joined(full, _checked(benchmark, "the benchmark"))
    why = _ruin(full)  # the whole run's: a benchmark ending earlier must not hide it
    if why is not None:
        if len(returns) != len(full):
            reference = None  # the benchmark does not cover the run; the page shows the run
        returns = full
    else:
        why = _degenerate(returns, reference, daily_days=len(full))

    out = Path(out)
    target = out.absolute()  # quantstats is only ever handed absolute paths
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.{os.getpid()}.partial")
    try:
        if why is None:
            _render(returns, reference, title=title, output=partial, daily_days=len(full))
            page = _offline(partial.read_text(encoding="utf-8"))
        else:
            page = _plain_page(returns, reference, title=title, why=why)
        _write(partial, page)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    _sync_directory(target.parent)
    return out


def daily_returns_from_prices(prices: pd.Series) -> pd.Series:
    """Daily returns on the engine's convention, from day-start prices (ruling R-BENCHMARK-HELPER).

    ``prices`` holds one price per UTC midnight: the 1h open at each day's 00:00 (BTC's, for the
    buy-and-hold benchmark). The return of day d is ``P(d + 1) / P(d) - 1``, indexed by d itself
    as the engine indexes its daily returns, so the two line up day for day; the last day has no
    next price and so no return. Prices are checked like daily returns (a float Series of finite
    values on strictly increasing UTC midnights), must be positive, and must be on consecutive
    days: a missing day would give the day before it a two-day return. A broken rule raises
    ``ValueError``.
    """

    values = _checked(prices, "prices").to_numpy()
    if (values <= 0.0).any():
        raise ValueError("prices must be positive")
    days = prices.index
    gaps = np.flatnonzero(np.diff(days.to_numpy()) != np.timedelta64(1, "D"))
    if gaps.size:
        missing = days[gaps[0]] + pd.Timedelta(days=1)
        raise ValueError(f"prices must be on consecutive days: {missing:%Y-%m-%d} is missing")
    index = days[:-1].as_unit("us").rename("day")
    return pd.Series(values[1:] / values[:-1] - 1.0, index=index, name=prices.name)


def _checked(series: object, what: str) -> pd.Series:
    """``series`` as float64 returns on tz-naive UTC days, or ``ValueError`` naming the first rule
    it breaks. The caller's series is not modified."""

    if not isinstance(series, pd.Series):
        raise ValueError(f"{what} must be a pandas Series, got {type(series).__name__}")
    if not is_float_dtype(series.dtype):
        raise ValueError(f"{what} must hold floats, got dtype {series.dtype}")
    values = series.to_numpy(dtype=np.float64, na_value=np.nan)
    if not np.isfinite(values).all():
        raise ValueError(f"{what} must be finite: no NaN, no missing value, no infinity")
    days = series.index
    if not isinstance(days, pd.DatetimeIndex):
        raise ValueError(f"{what} must be indexed by a DatetimeIndex, got {type(days).__name__}")
    if days.tz is None:
        raise ValueError(f"{what} must be indexed by tz-aware UTC days, got naive timestamps")
    if days.dtype != pd.DatetimeTZDtype(unit=days.unit, tz="UTC"):
        raise ValueError(f"{what} must be indexed in UTC, not {days.tz}")
    if days.hasnans:
        raise ValueError(f"{what} has a missing timestamp (NaT) in its index")
    if not (days == days.normalize()).all():
        raise ValueError(f"{what} must be indexed by UTC midnights, one return per day")
    if days.has_duplicates:
        raise ValueError(f"{what} has duplicate days")
    if not days.is_monotonic_increasing:
        raise ValueError(f"{what} must be in increasing day order")
    return pd.Series(values, index=days.tz_localize(None), name=series.name)


def _joined(returns: pd.Series, reference: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Both series on the days they share: an inner join."""

    returns = returns[returns.index.isin(reference.index)]
    return returns, reference.reindex(returns.index)


def _ruin(returns: pd.Series) -> str | None:
    """The first day of a return of -100% or worse, as a plain page's reason; None if none."""

    ruined = np.flatnonzero(returns.to_numpy() <= -1.0)
    return f"ruin on {returns.index[ruined[0]]:%Y-%m-%d}" if ruined.size else None


def _degenerate(returns: pd.Series, reference: pd.Series | None, *, daily_days: int) -> str | None:
    """Why the joined series (no ruin in the run) get a plain page instead of a quantstats one;
    None if they do not."""

    days = len(returns)
    if days < _MIN_DAYS:
        shared = ""
        if reference is not None:
            shared = " shared with the benchmark"
            if days != daily_days:
                shared += f" (daily returns have {daily_days})"
        return (
            f"too short: {days} {'day' if days == 1 else 'days'}{shared}; a full tearsheet needs "
            f"at least {_MIN_DAYS}"
        )
    if _flat(returns):
        return "no variance: the daily returns are constant"
    if reference is not None and _flat(reference):
        return "no variance: the benchmark's returns are constant"
    if _price_like(returns):
        return "returns quantstats would misread as prices"
    if reference is not None and _price_like(reference):
        return "benchmark returns quantstats would misread as prices"
    return None


def _flat(series: pd.Series) -> bool:
    with np.errstate(over="ignore", invalid="ignore"):
        return bool(np.std(series.to_numpy(), ddof=1) <= _NO_VARIANCE)


def _price_like(returns: pd.Series) -> bool:
    """What quantstats reads as prices, and charts as their percent changes: no negative value
    and a value of 1 or more (its own test is ``min >= 0 and max >= 1``)."""

    return bool(returns.min() >= 0.0 and returns.max() >= 1.0)


def _label(reference: pd.Series) -> str:
    """The benchmark's name if it is a plain one, else "Benchmark". quantstats writes the label
    into the page's header unescaped (and upper-cases it), and escaping it would double-escape it
    in quantstats' tables: so a name is used only when it is ``_LABEL`` characters."""

    name = reference.name
    return name if isinstance(name, str) and _LABEL.fullmatch(name) else "Benchmark"


# --------------------------------------------------------------------------------------------------
# the quantstats page


def _render(
    returns: pd.Series,
    reference: pd.Series | None,
    *,
    title: str,
    output: Path,
    daily_days: int,
) -> None:
    named: dict[str, object] = {}
    if reference is not None:
        named["benchmark_title"] = _label(reference)
        if len(returns) != daily_days:  # the header says when the join dropped days of the run
            named["parameters"] = {"Shared days": f"{len(returns)} of {daily_days}"}
    with _RENDER_LOCK, _plot_config(output.parent):
        import quantstats  # the one v8 module that imports quantstats (global constraints)

        with _drawing_on_agg(), _quiet(), _workarounds(quantstats):
            quantstats.reports.html(
                returns,
                benchmark=reference,
                title=html.escape(title),
                output=str(output),
                periods_per_year=_DAYS,
                match_dates=False,
                **named,
            )


@contextlib.contextmanager
def _plot_config(directory: Path) -> Iterator[None]:
    """A cleared jail environment has neither a HOME nor a passwd database."""
    if os.environ.get("MPLCONFIGDIR"):
        yield
        return
    try:
        Path.home()
    except (RuntimeError, KeyError):
        # Keep all temporary plotting state beside the writable report. Do not
        # depend on /tmp or change the process's home directory.
        prior = os.environ.get("MPLCONFIGDIR")
        with tempfile.TemporaryDirectory(prefix=".t8-plot-", dir=directory) as temporary:
            os.environ["MPLCONFIGDIR"] = temporary
            try:
                yield
            finally:
                if prior is None:
                    os.environ.pop("MPLCONFIGDIR", None)
                else:
                    os.environ["MPLCONFIGDIR"] = prior
    else:
        yield


@contextlib.contextmanager
def _drawing_on_agg() -> Iterator[None]:
    """pyplot on Agg for the duration. Every figure opened meanwhile is closed afterwards, and a
    backend the caller had chosen is restored (see the module docstring)."""

    import matplotlib  # ruling R-TEARSHEET-MPL: quantstats' plotting library, imported only here
    import matplotlib.pyplot as plt

    chosen = matplotlib.get_backend(auto_select=False)  # None while nobody has chosen one
    open_before = set(plt.get_fignums())
    plt.switch_backend("agg")
    try:
        yield
    finally:
        for number in set(plt.get_fignums()) - open_before:
            plt.close(number)
        if chosen is not None:
            plt.switch_backend(chosen)


class _DropArialNotice(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.getMessage() != _ARIAL_NOTICE


@contextlib.contextmanager
def _quiet() -> Iterator[None]:
    """Silence the three known noises of a render, and nothing else (see the module docstring)."""

    font_log = logging.getLogger("matplotlib.font_manager")
    notice = _DropArialNotice()
    with warnings.catch_warnings(), np.errstate(divide="ignore", invalid="ignore"):
        warnings.filterwarnings(
            "ignore",
            message=_VERT_NOTICE,
            category=PendingDeprecationWarning,
            module=r"seaborn\.",
        )
        font_log.addFilter(notice)
        try:
            yield
        finally:
            font_log.removeFilter(notice)


@contextlib.contextmanager
def _workarounds(quantstats: ModuleType) -> Iterator[None]:
    """Two quantstats defects, worked around for the duration of a render and put back after.

    - ``reports.html`` calls ``reports.metrics`` without passing ``match_dates`` on, and
      ``metrics`` then defaults to trimming a benchmarked series to its first non-zero day: its
      table would leave out the days a strategy sat in cash. ``metrics`` gets
      ``match_dates=False``.
    - ``utils._prepare_returns`` caches its results under a hash of values and index alone, and a
      Series hashes like a one-column DataFrame of the same values. A series rendered without a
      benchmark and then with one got a DataFrame back where a Series belonged, and the second
      render failed. The cache is off: a key of None means "do not cache".
    """

    reports, utils = quantstats.reports, quantstats.utils
    metrics, cache_key = reports.metrics, utils._generate_cache_key
    reports.metrics = functools.partial(metrics, match_dates=False)
    utils._generate_cache_key = _no_cache_key
    try:
        yield
    finally:
        reports.metrics = metrics
        utils._generate_cache_key = cache_key


def _no_cache_key(*args: object) -> None:
    return None


def _offline(page: str) -> str:
    """quantstats' page without its references off the machine (see the module docstring)."""

    page = _FETCHED_LINK.sub("", page)
    page = _LINKED_TEXT.sub(r"\1", page)
    page = _SVG_PROLOGUE.sub("", page)
    page = _SVG_METADATA.sub("", page)
    return _SVG_NAMESPACE.sub("", page)


# --------------------------------------------------------------------------------------------------
# the plain page


def _plain_page(returns: pd.Series, reference: pd.Series | None, *, title: str, why: str) -> str:
    """A self-contained page for a degenerate series: no quantstats, no script, no reference off
    the machine."""

    days = len(returns)
    span = f"{returns.index[0]:%Y-%m-%d} to {returns.index[-1]:%Y-%m-%d}" if days else "none"
    facts = [
        ("Days", span),
        ("Day count", str(days)),
        ("Cumulative return", f"{_cumulative(returns):+.2%}"),
    ]
    columns = ["Day", "Return"]
    if reference is not None:
        label = _label(reference)
        facts.append((f"{label} cumulative return", f"{_cumulative(reference):+.2%}"))
        columns.append(label)
    rows = "".join(f"<tr><th>{_e(name)}</th><td>{_e(value)}</td></tr>" for name, value in facts)
    body = f"<table>{rows}</table>\n"
    if 0 < days <= _TABLE_DAYS:
        series = [returns] if reference is None else [returns, reference]
        head = "".join(f"<th>{_e(column)}</th>" for column in columns)
        lines = []
        for position, day in enumerate(returns.index):
            cells = "".join(f"<td>{s.iloc[position]:+.4%}</td>" for s in series)
            lines.append(f"<tr><td>{day:%Y-%m-%d}</td>{cells}</tr>")
        body += f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(lines)}</tbody></table>\n"
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{_e(title)}</title>\n<style>{_PLAIN_STYLE}</style>\n</head>\n<body>\n"
        f"<h1>{_e(title)}</h1>\n<p>No full tearsheet: {_e(why)}.</p>\n{body}</body>\n</html>\n"
    )


def _cumulative(series: pd.Series) -> float:
    """``prod(1 + r) - 1``: -100% once a day returns -100%, +0% for no days."""

    with np.errstate(over="ignore", invalid="ignore"):
        return float(np.prod(1.0 + series.to_numpy())) - 1.0


def _e(text: str) -> str:
    return html.escape(text, quote=False)


# --------------------------------------------------------------------------------------------------
# writing


def _write(path: Path, text: str) -> None:
    """Replace ``path``'s content with ``text`` and fsync it."""

    with path.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _sync_directory(path: Path) -> None:
    """fsync a directory's entries, so that a crash cannot undo the rename into it."""

    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


__all__ = ["daily_returns_from_prices", "tearsheet"]
