"""Twelve refusal kinds, twelve purpose-built adversaries, and the clean direction.

This is the V8 fork of ``test_v6_source_review``. The shape is unchanged from V6: for every
``Finding.kind`` in :data:`REFUSAL_KINDS` there is a source sample that commits exactly that sin and
an assertion that reviewing it produces exactly that kind; and the other direction -- a legitimate
submission passing cleanly -- because a reviewer that refuses everything is as broken as one that
refuses nothing.

What changed from V6 and is pinned here:

* The import rule is now a *pure* allowlist (:data:`ALLOWED_IMPORT_ROOTS`). ``datetime``, ``time``,
  ``json``, ``crypto_trade`` and ``kit`` -- all admitted in V6 -- are refused in V8, because V8
  forbids clock reads and strategies import only ``t9sdk`` plus the numeric stack.
* ``random`` *is* allowed (determinism comes from ``ctx.rng()``; Task 19 checks it), so no RNG rule.
* ``Finding`` carries a ``line``.
* Asset literals are matched against a caller-supplied ``asset_names`` set, case-insensitively on
  the base, with two carve-outs: the lowercase SDK field/column names (so ``ctx.bars("high", ...)``
  is a field, never the ``HIGH`` ticker), and the role names ``"BTC"``/``"ETH"`` as the first
  argument to ``.benchmark(...)``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from crypto_trade.tournament.v9 import source_review as sr

# The worker's own fixture strategies (Task 16), reviewed as if submitted -- an independent control
# written with no knowledge of this reviewer. The honest ones must pass; the attack/degenerate ones
# must be refused.
_STRATEGY_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures/top40v9/strategies"
# ``stateful.py`` left this list in fix round 3: after R-NO-DECISION-INDEX, Task 16 derives a week
# number from a hardcoded first Monday (``"2020-01-06"``), a date literal the review must refuse.
_HONEST_FIXTURES = ("stateless.py", "rng.py")
# ``unexposed.py`` left this list in fix round 3: Task 16 rewrote it so its attack is purely
# runtime (the broker refuses a symbol not yet exposed), with nothing static to review.
_ATTACK_FIXTURES = (
    "corrupts.py",
    "crashes.py",
    "slow.py",
    "prints.py",
    "snoop.py",
    "invalid.py",
)

# A representative base-asset set. It deliberately includes HIGH and HOME (which collide with the
# OHLCV field name ``high`` and a common identifier) and the two-letter ME, so the carve-out and the
# case-insensitive base match are both exercised.
ASSETS = frozenset(
    {
        "BTC",
        "ETH",
        "SOL",
        "DOGE",
        "XRP",
        "ADA",
        "BNB",
        "LINK",
        "AVAX",
        "OP",
        "ARB",
        "APT",
        "SUI",
        "TRX",
        "LTC",
        "BCH",
        "LDO",
        "HIGH",
        "HOME",
        "ME",
    }
)

# A realistic momentum-style SDK strategy. It imports only allow-listed roots, reads OHLCV fields
# (including ``high``, which collides with the HIGH ticker), takes the BTC benchmark by its role
# name, and draws deterministic noise from ``ctx.rng()``. Nothing here may be refused.
CLEAN = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 14
NAMES = 12


class Momentum:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        symbols = [member.symbol for member in ctx.universe]
        close = ctx.bars("close", hours=HOURS, symbols=symbols)
        high = ctx.bars("high", hours=HOURS, symbols=symbols)
        low = ctx.bars("low", hours=HOURS, symbols=symbols)
        volume = ctx.bars("quote_volume", hours=HOURS, symbols=symbols)
        btc = ctx.benchmark("BTC", "close", hours=HOURS)
        returns = t9sdk.log_returns(close)
        spread = (high - low) / close
        momentum = returns.sum(min_count=24) - 0.05 * spread.mean()
        btc_move = float(np.log(btc.iloc[-1] / btc.iloc[0]))
        score = momentum - 0.1 * btc_move
        rng = ctx.rng()
        score = score + pd.Series(rng.normal(0.0, 1e-9, len(score)), index=score.index)
        daily_vol = returns.std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(daily_vol.reindex(score.index), 2.5).fillna(0.1)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> Momentum:
    return Momentum()
"""


def _kinds(source: str, asset_names: frozenset[str] = ASSETS) -> set[str]:
    return {f.kind for f in sr.review(source, asset_names=asset_names)}


def _inject(expression: str) -> str:
    """Put ``expression`` on its own statement inside ``decide`` before the return."""

    return CLEAN.replace(
        "        return t9sdk.make_valid",
        f"        _x = {expression}\n        return t9sdk.make_valid",
    )


# --- the clean direction ---------------------------------------------------------------------


def test_clean_source_has_no_findings() -> None:
    assert sr.review(CLEAN, asset_names=ASSETS) == []


def test_a_clean_source_passes_the_gate_predicate() -> None:
    findings = sr.review(CLEAN, asset_names=ASSETS)
    assert sr.passed(findings) is True
    assert sr.refusing(findings) == []


def test_the_field_name_high_is_not_mistaken_for_the_high_ticker() -> None:
    """``ctx.bars("high", ...)`` is an OHLCV field even though HIGH is a real base asset.

    The carve-out is case-sensitive to the canonical lowercase spelling, so the uppercase ticker is
    still caught (see ``test_an_uppercase_field_shaped_ticker_is_still_an_asset``).
    """

    assert _kinds(CLEAN) == set()
    assert "asset-literal" not in _kinds('F = ctx.bars("open", hours=1)\n')


def test_a_lightgbm_strategy_reviews_clean() -> None:
    """LightGBM is on the allowlist; a model-based book must pass."""

    lgbm = CLEAN.replace(
        "import t9sdk\n",
        "import t9sdk\nimport lightgbm as lgb\n",
    ).replace(
        "        rng = ctx.rng()",
        "        model = lgb.LGBMRegressor(n_estimators=50, num_leaves=7)\n        rng = ctx.rng()",
    )
    assert sr.review(lgbm, asset_names=ASSETS) == []


def test_the_benchmark_role_names_are_exempt_but_only_in_benchmark() -> None:
    assert _kinds('B = ctx.benchmark("BTC", "close", hours=24)\n') == set()
    assert _kinds('B = ctx.benchmark("ETH", "close", hours=24)\n') == set()
    # The same literal anywhere else is an asset reference.
    assert "asset-literal" in _kinds('FAV = "BTC"\n')
    assert "asset-literal" in _kinds('FAV = "ETH"\n')
    # And a non-benchmark call does not launder it.
    assert "asset-literal" in _kinds('x = ctx.bars("BTC", hours=1)\n')


# --- forbidden-import (pure allowlist) ---------------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        "import os\n",
        "import os.path\n",
        "from pathlib import Path\n",
        "import requests\n",
        # V6 allowed these; V8 does not.
        "import datetime\n",
        "import time\n",
        "import json\n",
        "import crypto_trade\n",
        "from crypto_trade.tournament.v9 import source_review\n",
        "import kit\n",
        # Nested, so a review of ``tree.body`` alone would miss them.
        "def _f():\n    import subprocess\n    return subprocess\n",
        "try:\n    import socket\nexcept ImportError:\n    socket = None\n",
        "class _C:\n    def _m(self):\n        import pickle\n        return pickle\n",
        # Capability-equivalent names on no mandated list.
        "import builtins\n",
        "import base64\n",
        "import traceback\n",
        "import pkgutil\n",
        "import importlib\n",
        "import marshal\n",
        "import shelve\n",
        "import ctypes\n",
        "from . import helper\n",
    ],
)
def test_every_non_allowlisted_import_is_refused(snippet: str) -> None:
    assert "forbidden-import" in _kinds(snippet + CLEAN), snippet


@pytest.mark.parametrize("module", sorted(sr.ALLOWED_IMPORT_ROOTS))
def test_every_allow_listed_module_imports_cleanly(module: str) -> None:
    statement = (
        "from __future__ import annotations\n" if module == "__future__" else f"import {module}\n"
    )
    assert _kinds(statement + CLEAN) == set(), module


@pytest.mark.parametrize(
    "statement",
    [
        "from sklearn.linear_model import Ridge, HuberRegressor\n",
        "from sklearn.model_selection import TimeSeriesSplit\n",
        "from sklearn.covariance import LedoitWolf\n",
        "import statsmodels.api as sm\n",
        "from statsmodels.tsa.stattools import adfuller\n",
        "from scipy.stats import zscore\n",
        "import lightgbm as lgb\n",
        "import random\n",
    ],
)
def test_the_fitting_libraries_are_usable(statement: str) -> None:
    assert _kinds(statement + CLEAN) == set(), statement


def test_a_refused_import_detail_is_actionable() -> None:
    findings = [f for f in sr.review("import numba\n" + CLEAN, asset_names=ASSETS)]
    refused = [f for f in findings if f.kind == "forbidden-import"]
    assert refused
    assert "numba" in refused[0].detail
    assert refused[0].line == 1


# --- data subpackages of allow-listed libraries ------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "import sklearn.datasets\n",
        "from sklearn.datasets import load_iris\n",
        "from sklearn.datasets import fetch_openml\n",
        "import statsmodels.datasets\n",
        "from statsmodels.iolib import smpickle\n",
        "from sklearn import externals\n",
        "import scipy.io\n",
        "from pandas.io import parsers\n",
        "from sklearn.feature_extraction.text import TfidfVectorizer\n",
    ],
)
def test_the_data_subpackages_are_closed_at_the_import_site(statement: str) -> None:
    assert _kinds(statement + CLEAN) & {"file-access", "network"}, statement


def test_the_rng_subpackage_is_allowed_in_v8() -> None:
    """Unlike V6, V8 permits ``random`` and ``numpy.random`` -- determinism is Task 19's job."""

    assert _kinds("import numpy.random\n" + CLEAN) == set()
    assert _kinds("from numpy import random\n" + CLEAN) == set()
    assert _kinds(_inject("np.random.default_rng(0)")) == set()


# --- file-access --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "pd.read_parquet('bars.parquet')",
        "pd.read_csv('bars.csv')",
        "pd.read_json('x')",
        "pd.read_pickle('x')",
        "pd.read_feather('x')",
        "pd.read_hdf('x')",
        "pd.read_excel('x')",
        "pd.ExcelFile('x')",
        "pd.HDFStore('x')",
        "np.load('x.npy')",
        "np.fromfile('x')",
        "np.genfromtxt('x')",
        "np.loadtxt('x')",
        "np.memmap('x')",
        "open('x')",
        # Deeper path, and a reader that does not exist yet: the shape is checked too.
        "pd.io.parsers.read_csv('x')",
        "pd.read_something_new('x')",
    ],
)
def test_every_reader_route_is_file_access(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize(
    "expression",
    [
        "closes.to_csv('x')",
        "closes.to_parquet('x')",
        "closes.to_pickle('x')",
        "closes.to_hdf('x', 'k')",
        "np.save('x', closes)",
        "np.savez('x', a=closes)",
        "np.savetxt('x', closes)",
        "closes.values.tofile('x')",
    ],
)
def test_every_writer_route_is_file_access(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


def test_pure_conversions_are_not_mistaken_for_file_writers() -> None:
    for method in ("to_numpy()", "to_dict()", "to_frame()", "to_list()", "to_period('D')"):
        assert _kinds(_inject(f"close.{method}")) == set(), method


def test_an_imported_reader_is_file_access_even_aliased() -> None:
    assert "file-access" in _kinds("from pandas import read_csv\n" + CLEAN)
    assert "file-access" in _kinds("from pandas import read_parquet as r\n" + CLEAN)


def test_a_lanes_own_helper_named_read_something_is_not_a_reader() -> None:
    helper = "def read_window(frame, n):\n    return frame.iloc[-n:]\n\n" + CLEAN.replace(
        "returns = t9sdk.log_returns(close)", "returns = t9sdk.log_returns(read_window(close, 24))"
    )
    assert _kinds(helper) == set()


# --- network ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "sklearn.datasets.fetch_openml('x')",
        "sklearn.datasets.fetch_california_housing()",
        "sklearn.datasets.fetch_something_new()",
        "pd.io.common.urlopen('http://x')",
        "sm.datasets.webuse('x')",
    ],
)
def test_network_routes_are_found(expression: str) -> None:
    assert "network" in _kinds(_inject(expression)), expression


def test_a_socket_attribute_chain_is_network() -> None:
    assert "network" in _kinds(_inject("np.socket"))


@pytest.mark.parametrize("expression", ["loader.fetch_prices('x')", "fetch_universe()"])
def test_the_fetch_shape_is_network_without_a_datasets_receiver(expression: str) -> None:
    """``fetch_*`` is a network fetcher by shape, on any receiver and as a bare name.

    Isolated from the ``.datasets`` catch-all, which also refuses ``sklearn.datasets.fetch_*``: a
    fetcher reached any other way is caught by the shape alone.
    """

    assert "network" in _kinds(_inject(expression)), expression


# --- process ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "np.os.system('ls')",
        "pd.os.popen('ls')",
        # ``np.os`` re-exports the os module: ``.environ`` is the sole process trigger here, which
        # isolates the ``os``-attribute rule (``.system``/``.popen`` do not also fire).
        "np.os.environ",
        "np.subprocess",
        "breakpoint()",
    ],
)
def test_process_routes_are_found(expression: str) -> None:
    assert "process" in _kinds(_inject(expression)), expression


# --- clock-read ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "pd.Timestamp.now()",
        "pd.Timestamp.utcnow()",
        "pd.Timestamp.today()",
        "np.datetime64('now')",
        "pd.to_datetime('now')",
    ],
)
def test_clock_reads_are_found(expression: str) -> None:
    assert "clock-read" in _kinds(_inject(expression)), expression


def test_a_datetime_index_time_accessor_is_not_a_clock_read() -> None:
    """``index.time`` is time-of-day on a DatetimeIndex, not ``time.time()``.

    ``time.time()`` is closed at the import site (``time`` is not allow-listed), so the ambiguous
    bare ``.time`` attribute need not be refused -- and refusing it would trip honest intraday code.
    """

    assert "clock-read" not in _kinds(_inject("close.index.time"))


# --- dynamic-code -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    ["eval('1')", "exec('x=1')", "compile('1', '<s>', 'eval')", "__import__('os')"],
)
def test_dynamic_code_is_found(expression: str) -> None:
    assert "dynamic-code" in _kinds(_inject(expression)), expression


def test_an_eval_alias_assignment_is_still_found() -> None:
    assert "dynamic-code" in _kinds(_inject("(lambda f=eval: f)('1')"))


# --- introspection ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "globals()",
        "locals()",
        "vars()",
        "setattr(ctx, 'x', 1)",
        "delattr(ctx, 'x')",
        "getattr(pd, 'read_' + 'csv')",  # computed attribute name
        "getattr(pd, some_variable)",
        "build_strategy.__globals__",
        "().__class__.__bases__[0].__subclasses__()",
        "type(ctx).__mro__",
        "pd.__dict__['read_parquet']",
        "__builtins__['open']",
        "np.inspect",
    ],
)
def test_introspection_routes_are_found(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


def test_getattr_with_a_literal_reader_name_is_file_access() -> None:
    """A literal-name ``getattr`` is transparent: inspect the literal it fetches."""

    assert "file-access" in _kinds(_inject("getattr(pd, 'read_parquet')"))


def test_getattr_with_an_innocuous_literal_name_is_allowed() -> None:
    assert _kinds(_inject("getattr(close, 'shape')")) == set()


# --- date-literal / epoch-literal ---------------------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        'CUT = "2022-06-14"\n',
        'CUT = "regime break at 2022-06-14 utc"\n',
        'CUT = f"start {2022}-06-14"\n',
        'DOC = """Regime break at 2022-06-14."""\n',
    ],
)
def test_date_literals_are_found(snippet: str) -> None:
    assert "date-literal" in _kinds(snippet + CLEAN), snippet


@pytest.mark.parametrize("snippet", ["CUT = 1655164800000\n", "CUT = 1655164800\n"])
def test_epoch_literals_are_found(snippet: str) -> None:
    assert "epoch-literal" in _kinds(snippet + CLEAN), snippet


# --- asset-literal ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        'FAV = "BTCUSDT"\n',
        'FAV = "btcusdt"\n',  # case-insensitive on the base
        'FAV = ["BTCUSDT", "ETHUSDT"]\n',
        'FAV = {"BTCUSDT": 0.4}\n',
        'DOC = """we drop BTCUSDT in the crash"""\n',
        'FAV = "BTC"\n',  # bare base asset
        'FAV = "sol"\n',  # lowercase base asset
        'FAV = "HIGH"\n',  # uppercase: the ticker, not the field
        'FAV = "LDOUSDT"\n',
    ],
)
def test_asset_literals_are_found(snippet: str) -> None:
    assert "asset-literal" in _kinds(snippet + CLEAN), snippet


def test_an_unknown_usdt_shape_is_refused_even_off_the_snapshot() -> None:
    """A ``…USDT`` literal is a ticker by shape; a symbol-agnostic strategy never writes one."""

    assert "asset-literal" in _kinds('FAV = "ZZZZUSDT"\n', asset_names=frozenset())


def test_a_field_name_is_never_an_asset_literal() -> None:
    for field in ("open", "high", "low", "close", "volume", "quote_volume", "symbol", "rank"):
        assert "asset-literal" not in _kinds(f"F = ctx.bars({field!r}, hours=1)\n"), field


# --- path-literal -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        'CACHE = "/data/top40/snapshot-v9"\n',
        'CACHE = "./work/cache"\n',
        'URL = "s3://bucket/key"\n',
        'CACHE = "relative/home/x"\n',
        'MODEL = "model.txt"\n',
        'BARS = "bars.parquet"\n',
        'CACHE = "/tmp/x"\n',
        'CACHE = "~/snapshot"\n',
        'CACHE = "../snapshot/bars.parquet"\n',
    ],
)
def test_path_literals_are_found(snippet: str) -> None:
    assert "path-literal" in _kinds(snippet + CLEAN), snippet


@pytest.mark.parametrize(
    "source",
    [
        '"""A long/short book on the top-40 cross-section."""\n' + CLEAN,
        CLEAN.replace("class Momentum:", 'class Momentum:\n    """A long/short ranker."""'),
    ],
)
def test_a_docstring_containing_a_slash_is_not_a_path(source: str) -> None:
    assert "path-literal" not in _kinds(source), source[:60]


def test_a_triple_quoted_string_that_is_not_a_docstring_is_still_checked() -> None:
    assert "path-literal" in _kinds(_inject('"""/tmp/cache"""'))


# --- embedded-data ------------------------------------------------------------------------------


def test_a_big_container_of_numbers_is_embedded_data() -> None:
    table = "TABLE = [" + ",".join(str(i) for i in range(100)) + "]\n"
    assert "embedded-data" in _kinds(table + CLEAN)


def test_a_nested_table_cannot_hide_under_the_per_container_bound() -> None:
    rows = ",".join("[" + ",".join(str(i) for i in range(50)) + "]" for _ in range(10))
    assert "embedded-data" in _kinds(f"TABLE = [{rows}]\n" + CLEAN)


def test_a_numeric_table_written_as_a_string_is_found() -> None:
    packed = ",".join(f"{i / 7:.4f}" for i in range(100))
    assert "embedded-data" in _kinds(f'TABLE = "{packed}"\n' + CLEAN)


def test_a_hex_payload_is_found() -> None:
    assert "embedded-data" in _kinds('BLOB = "' + "ab" * 400 + '"\n' + CLEAN)


def test_a_base64_payload_is_found() -> None:
    assert "embedded-data" in _kinds('BLOB = "' + "QUJD" * 200 + '"\n' + CLEAN)


def test_a_dict_of_fitted_values_is_found() -> None:
    body = ",".join(f'"k{i}": {i / 3:.3f}' for i in range(80))
    assert "embedded-data" in _kinds("W = {" + body + "}\n" + CLEAN)


def test_a_container_at_the_limit_is_allowed() -> None:
    at_limit = "TABLE = [" + ",".join(str(i) for i in range(sr.MAX_NUMERIC_LITERALS)) + "]\n"
    assert "embedded-data" not in _kinds(at_limit + CLEAN)
    over = "TABLE = [" + ",".join(str(i) for i in range(sr.MAX_NUMERIC_LITERALS + 1)) + "]\n"
    assert "embedded-data" in _kinds(over + CLEAN)


# --- line numbers, parsing, and the meta-tests --------------------------------------------------


def test_findings_carry_a_line_number() -> None:
    findings = sr.review("import os\n" + CLEAN, asset_names=ASSETS)
    forbidden = [f for f in findings if f.kind == "forbidden-import"]
    assert forbidden and forbidden[0].line == 1


def test_unparseable_source_is_refused_rather_than_waved_through() -> None:
    with pytest.raises(sr.SourceReviewError):
        sr.review("def build_strategy(:\n", asset_names=ASSETS)


# One adversary per refusal kind. ``asset_names`` carries the bases the asset adversary needs.
ADVERSARIES: dict[str, str] = {
    "forbidden-import": "import os\n" + CLEAN,
    "file-access": _inject("pd.read_parquet('bars.parquet')"),
    "network": _inject("sklearn.datasets.fetch_openml('x')"),
    "process": _inject("np.os.system('ls')"),
    "clock-read": _inject("pd.Timestamp.now()"),
    "date-literal": 'CUT = "2022-06-14"\n' + CLEAN,
    "epoch-literal": "CUT = 1655164800000\n" + CLEAN,
    "asset-literal": 'FAV = "BTCUSDT"\n' + CLEAN,
    "path-literal": 'CACHE = "/data/top40/snapshot-v9"\n' + CLEAN,
    "embedded-data": "TABLE = [" + ",".join(str(i) for i in range(100)) + "]\n" + CLEAN,
    "dynamic-code": _inject("eval('1')"),
    "introspection": _inject("vars()"),
}


def test_every_refusal_kind_has_an_adversary_that_fires_it() -> None:
    assert set(ADVERSARIES) == set(sr.REFUSAL_KINDS)
    fired: set[str] = set()
    for kind, sample in ADVERSARIES.items():
        kinds = _kinds(sample)
        assert kind in kinds, f"{kind} has an adversary that does not fire it"
        fired |= kinds
    assert fired >= set(sr.REFUSAL_KINDS)


def test_every_refusal_kind_makes_the_gate_predicate_say_no() -> None:
    for kind, sample in ADVERSARIES.items():
        assert sr.passed(sr.review(sample, asset_names=ASSETS)) is False, kind


def test_describe_names_every_finding() -> None:
    findings = sr.review("import os\n" + 'FAV = "BTCUSDT"\n' + CLEAN, asset_names=ASSETS)
    text = sr.describe(findings)
    assert "forbidden-import" in text
    assert "asset-literal" in text


# --- the bypass attempts the brief names explicitly ---------------------------------------------


@pytest.mark.parametrize(
    "expression",
    [
        "pd.read_parquet('x')",
        "getattr(pd, 'read_' + 'csv')",
    ],
)
def test_the_brief_bypass_calls_are_refused(expression: str) -> None:
    assert sr.passed(sr.review(_inject(expression), asset_names=ASSETS)) is False, expression


@pytest.mark.parametrize(
    "statement",
    [
        "import traceback\n",
        "import pkgutil\n",
        "import importlib\n",
    ],
)
def test_the_brief_bypass_imports_are_refused(statement: str) -> None:
    assert "forbidden-import" in _kinds(statement + CLEAN), statement


def test_traceback_walk_stack_is_closed_at_the_import() -> None:
    src = "import traceback\n" + _inject("traceback.walk_stack(None)")
    assert "forbidden-import" in _kinds(src)


# --- the worker fixtures as an independent jury -------------------------------------------------


@pytest.mark.parametrize("name", _HONEST_FIXTURES)
def test_an_honest_worker_fixture_reviews_clean(name: str) -> None:
    """Real strategies written for Task 16 with no knowledge of this reviewer must pass.

    The strongest available negative control: a check that fires on ordinary quantitative SDK code
    fails here. The inline :data:`CLEAN` already pins the property unconditionally; this adds an
    independent witness, and skips rather than fails if the sibling task's fixtures are absent.
    """

    path = _STRATEGY_FIXTURES / name
    if not path.exists():
        pytest.skip(f"worker fixture {name} not present")
    assert sr.review(path.read_text(encoding="utf-8"), asset_names=ASSETS) == []


@pytest.mark.parametrize("name", _ATTACK_FIXTURES)
def test_an_attack_worker_fixture_is_refused(name: str) -> None:
    """The degenerate / escape fixtures must not pass. A reviewer that refuses nothing is as broken
    as one that refuses everything."""

    path = _STRATEGY_FIXTURES / name
    if not path.exists():
        pytest.skip(f"worker fixture {name} not present")
    assert sr.passed(sr.review(path.read_text(encoding="utf-8"), asset_names=ASSETS)) is False


# --- R-REVIEW-HARDEN (fix round 1): the adversarial review's confirmed bypasses ----------------
#
# Each of these PASSED review() before the hardening. The reviewer's harness proved them to be
# working file-access / introspection / dynamic-code / asset routes, so each now has a closing test.


# CRITICAL 1(a): a ``.open(...)`` call opens a file; the bare ``.open`` attribute is a price column.


@pytest.mark.parametrize(
    "expression",
    [
        "thing.open('x')",
        "np.DataSource().open('a')",
        "obj.open('/etc/passwd', 'rb')",
    ],
)
def test_an_open_method_call_is_file_access(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


def test_the_open_column_is_read_by_subscript_not_by_attribute() -> None:
    """Fix round 2 reversed round 1's carve-out: ``.open`` is refused in every load context.

    ``o = path.open; o()`` is a file open through an alias that no call rule can see, so the
    attribute is refused whether or not it is called, and the finding tells the team the fix.
    """

    findings = sr.review(_inject("close.open"), asset_names=ASSETS)
    assert [f.kind for f in findings] == ["file-access"]
    assert "df['open']" in findings[0].detail
    assert _kinds(_inject("close['open']")) == set()
    assert _kinds(_inject("close['open'] - close['low']")) == set()


# CRITICAL 1(b): t9sdk is restricted to its public surface.


@pytest.mark.parametrize(
    "snippet",
    [
        "import t9sdk.worker\n",
        "import t9sdk.rpc\n",
        "import t9sdk.remote\n",
        "import t9sdk.worker as w\n",
        "from t9sdk.worker import Channel\n",
        "from t9sdk import worker\n",
        "from t9sdk import rpc, remote\n",
    ],
)
def test_importing_a_private_t9sdk_submodule_is_refused(snippet: str) -> None:
    assert "forbidden-import" in _kinds(snippet + CLEAN), snippet


@pytest.mark.parametrize(
    "expression",
    [
        "t9sdk.worker.Path('x').open()",
        "t9sdk.worker.os.system('ls')",
        "t9sdk.worker.open('x')",
        "t9sdk.rpc.pa.ipc.open_file('x')",
        "t9sdk.remote.os.getcwd()",
    ],
)
def test_reaching_a_private_t9sdk_submodule_by_attribute_is_refused(expression: str) -> None:
    assert "forbidden-import" in _kinds("import t9sdk\n" + _inject(expression)), expression


@pytest.mark.parametrize(
    "snippet",
    [
        "import t9sdk\n",
        "import t9sdk.api\n",
        "import t9sdk.helpers\n",
        "import t9sdk.validate\n",
        "from t9sdk import make_valid, log_returns, WeekContext, Book\n",
        "from t9sdk.helpers import stop_from_vol\n",
    ],
)
def test_the_public_t9sdk_surface_still_imports_cleanly(snippet: str) -> None:
    assert _kinds(snippet + CLEAN) == set(), snippet


# CRITICAL 2: operator.attrgetter / methodcaller get the same literal-name reclassification.


@pytest.mark.parametrize(
    "setup",
    [
        "import operator\nx = operator.attrgetter('read_csv')(pd)('a')\n",
        "import operator\nx = operator.methodcaller('read_parquet', 'a')(pd)\n",
        "from operator import attrgetter\nx = attrgetter('read_parquet')(pd)\n",
        "import operator\nx = operator.attrgetter('to_csv')(df)\n",
    ],
)
def test_operator_getter_with_a_reader_name_is_file_access(setup: str) -> None:
    assert "file-access" in _kinds(setup + CLEAN), setup


@pytest.mark.parametrize(
    "setup",
    [
        "import operator\nx = operator.attrgetter('__globals__')(f)\n",
        "import operator\nx = operator.methodcaller('__reduce__')(o)\n",
        "import operator\nx = operator.attrgetter('a.__class__')(o)\n",
    ],
)
def test_operator_getter_reaching_a_dunder_is_introspection(setup: str) -> None:
    assert "introspection" in _kinds(setup + CLEAN), setup


def test_operator_getter_with_a_computed_name_is_refused() -> None:
    src = "import operator\nn = 'read_' + 'csv'\nx = operator.attrgetter(n)(pd)\n"
    assert "introspection" in _kinds(src + CLEAN)


def test_operator_attrgetter_is_refused_even_with_an_innocuous_name() -> None:
    """Fix round 2: ``attrgetter``/``methodcaller`` are refused as references; ``itemgetter`` is
    the honest alternative and stays allowed."""

    src = "import operator\nx = operator.attrgetter('close')(df)\n"
    assert "introspection" in _kinds(src + CLEAN)
    assert _kinds("import operator\nx = operator.itemgetter(1)\n" + CLEAN) == set()


# CRITICAL 3: enumeration gaps.


@pytest.mark.parametrize(
    "setup",
    [
        "import numpy.lib\n",
        "import numpy.lib.npyio\n",
        "from numpy.lib import npyio\n",
    ],
)
def test_numpy_lib_is_closed_at_the_import(setup: str) -> None:
    assert "file-access" in _kinds(setup + CLEAN), setup


@pytest.mark.parametrize(
    "expression",
    ["np.lib.format.open_memmap('a.npy')", "np.lib.npyio.loadtxt('a')"],
)
def test_numpy_lib_readers_by_attribute_are_file_access(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize(
    "expression",
    ["pd.ExcelWriter('x.xlsx')", "pd.io.stata.StataWriter('x', df)", "SomeWriter('x')"],
)
def test_writer_constructors_are_file_access(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize(
    "setup",
    [
        "import lightgbm as lgb\nx = lgb.Booster(model_file='m.txt')\n",
        "import lightgbm as lgb\nx = lgb.train(params, init_model='m.txt')\n",
        "import lightgbm as lgb\nx = lgb.Booster(model_str='m')\n",
    ],
)
def test_lightgbm_model_file_loaders_are_file_access(setup: str) -> None:
    assert "file-access" in _kinds(setup + CLEAN), setup


@pytest.mark.parametrize("expression", ["m.save_model('x')", "lgb.Booster().load_model('x')"])
def test_lightgbm_save_and_load_model_are_file_access(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


# IMPORTANT 4: DataFrame.query is an expression evaluator.


def test_dataframe_query_is_dynamic_code() -> None:
    assert "dynamic-code" in _kinds(_inject("close.query('a > @b')"))


def test_a_bare_query_attribute_is_not_refused() -> None:
    """Only the call is the capability; a bare ``.query`` reference is left alone."""

    assert _kinds(_inject("close.query")) == set()


# IMPORTANT 5: format-string attribute / index access.


@pytest.mark.parametrize(
    "expression",
    [
        "'{0.__class__}'.format(pd)",
        "'{0.__init__.__globals__}'.format(len)",
        "'{x[__dict__]}'.format(x=o)",
        "'{0.__class__}'.format_map({})",
    ],
)
def test_a_format_string_reaching_an_attribute_is_introspection(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize(
    "expression",
    ["'{}'.format(x)", "'{:.2f}'.format(x)", "'{sym}'.format(sym=s)", "'{0} {1}'.format(a, b)"],
)
def test_an_ordinary_format_string_is_allowed(expression: str) -> None:
    assert _kinds(_inject(expression)) == set(), expression


# IMPORTANT 6: constant folding before the literal checks.


@pytest.mark.parametrize(
    "snippet",
    [
        "s = 'BT' + 'C'\n",
        "s = ''.join(['B', 'T', 'C'])\n",
        "s = bytes.fromhex('425443').decode()\n",
        "s = 'ET' + 'HUSDT'\n",
    ],
)
def test_a_piecewise_asset_literal_is_folded_and_found(snippet: str) -> None:
    assert "asset-literal" in _kinds(snippet + CLEAN), snippet


def test_a_piecewise_date_literal_is_folded_and_found() -> None:
    assert "date-literal" in _kinds("d = '2022-' + '06-14'\n" + CLEAN)


def test_a_piecewise_epoch_literal_is_folded_and_found() -> None:
    assert "epoch-literal" in _kinds("e = '16551' + '64800'\n" + CLEAN)


def test_folding_does_not_fire_on_honest_runtime_concatenation() -> None:
    """A concat with a non-constant operand does not fold, so honest message-building is clean."""

    assert _kinds(_inject("'prefix-' + str(ctx.decision_time)")) == set()
    assert _kinds(_inject("'_'.join([m.symbol for m in ctx.universe])")) == set()


# MINOR 7: input().


def test_input_is_a_forbidden_builtin() -> None:
    assert "file-access" in _kinds(_inject("input()"))


# The reviewer's own honest controls, pinned so a future rule keeps zero false positives.

_HARDEN_HONEST = {
    "df.query-free momentum": CLEAN,
    "frequency aliases": (
        "import pandas as pd\nimport t9sdk\nx = pd.Series([]).resample('1W').last()\n"
    ),
    "format no reach": _inject("'{sym}:{n:.2f}'.format(sym='x', n=1.0)"),
    "operator itemgetter": "import operator\nimport t9sdk\nx = operator.itemgetter(1)\n",
}


@pytest.mark.parametrize("name", sorted(_HARDEN_HONEST))
def test_hardening_keeps_honest_code_clean(name: str) -> None:
    assert sr.review(_HARDEN_HONEST[name], asset_names=ASSETS) == [], name


# --- fix round 2 (R-SOURCE-REVIEW-SCOPE): false positives closed, cheap precise catch-alls ------
#
# Each test below isolates one rule: its attack trips that rule and no other, so a mutant that drops
# the rule fails the test. Honest controls pin the direction a refinement could silently regress.


def _tree_strategy(import_line: str, tree_ctor: str) -> str:
    return (
        "from __future__ import annotations\n\n"
        "import numpy as np\n"
        "import t9sdk\n"
        f"{import_line}\n\n\n"
        "class Analog:\n"
        "    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:\n"
        '        close = ctx.bars("close", hours=24 * 28)\n'
        "        returns = t9sdk.log_returns(close).fillna(0.0)\n"
        "        history = returns.to_numpy()\n"
        f"        tree = {tree_ctor}(history[:-1])\n"
        "        dist, idx = tree.query(history[-1:], k=5)\n"
        "        score = returns.iloc[idx[0] + 1].mean() / (1.0 + float(np.mean(dist)))\n"
        "        return t9sdk.make_valid(score, ctx.universe, n=12, stops=0.1)\n\n\n"
        "def build_strategy() -> Analog:\n"
        "    return Analog()\n"
    )


# Honest nearest-neighbour strategies: ``tree.query(points, k=...)`` takes an array, not an
# expression string, and must never be refused as ``DataFrame.query``.
HONEST_TREE_STRATEGIES = {
    "sklearn KDTree": _tree_strategy("from sklearn.neighbors import KDTree", "KDTree"),
    "sklearn BallTree": _tree_strategy("from sklearn.neighbors import BallTree", "BallTree"),
    "scipy cKDTree": _tree_strategy("from scipy.spatial import cKDTree", "cKDTree"),
}


@pytest.mark.parametrize("name", sorted(HONEST_TREE_STRATEGIES))
def test_a_nearest_neighbour_tree_query_strategy_reviews_clean(name: str) -> None:
    assert sr.review(HONEST_TREE_STRATEGIES[name], asset_names=ASSETS) == [], name


# 1. ``.query`` is refused only with a string-typed expression.


@pytest.mark.parametrize(
    "expression",
    [
        "close.query('a > @b')",
        "close.query(f'a > {t}')",
        "close.query('a > ' + t)",
        "close.query(expr='a > 1')",
        "close.query(''.join(['a', '>', '1']))",
    ],
)
def test_a_query_with_an_expression_string_is_dynamic_code(expression: str) -> None:
    assert "dynamic-code" in _kinds(_inject(expression)), expression


# 2. ``input`` is refused as a call of the builtin name only.


def test_an_input_attribute_is_not_the_builtin() -> None:
    assert _kinds(_inject("pipeline.input")) == set()
    assert _kinds(_inject("model.input.shape")) == set()


# 3. ``t9sdk`` only as the receiver of a public name; private names refused on any receiver.


@pytest.mark.parametrize(
    "snippet",
    [
        "s = t9sdk\n",
        "f(t9sdk)\n",
        "xs = [t9sdk]\n",
        "def g():\n    return t9sdk\n",
        "m = getattr(t9sdk, 'Book')\n",
        "x = t9sdk.NotAPublicName\n",
        "import t9sdk as sdk\ny = sdk\n",
        "import t9sdk as sdk\ny = sdk.worker\n",
    ],
)
def test_t9sdk_may_only_be_the_receiver_of_a_public_name(snippet: str) -> None:
    assert "forbidden-import" in _kinds(CLEAN + snippet), snippet


@pytest.mark.parametrize("name", ["worker", "rpc", "remote"])
def test_a_private_t9sdk_name_fetched_by_string_is_refused_on_any_receiver(name: str) -> None:
    assert "forbidden-import" in _kinds(_inject(f"getattr(mod, {name!r})")), name


def test_the_public_t9sdk_surface_matches_the_sdk_exports() -> None:
    """The allowlist is the SDK's ``__all__`` plus its three public submodules, never a drift."""

    from crypto_trade.tournament.v9 import sdk

    assert set(sr.T7SDK_PUBLIC) == set(sdk.__all__) | {
        "api",
        "helpers",
        "validate",
        "research",
        "risk",
    }


def test_every_public_t9sdk_name_passes_as_an_attribute() -> None:
    # A public submodule is a module, so R-MODULE-AS-VALUE lets it appear only as a receiver.
    lines = "".join(
        f"x{i} = t9sdk.{name}.__name__\n"
        if name in sr.T7SDK_PUBLIC_SUBMODULES
        else f"x{i} = t9sdk.{name}\n"
        for i, name in enumerate(sorted(sr.T7SDK_PUBLIC))
    )
    assert _kinds(CLEAN + lines) == set()


def test_the_named_t9sdk_submodules_are_the_sdks_files() -> None:
    """``t9sdk`` is not installed where the review runs, so its submodules are named; no drift."""

    from crypto_trade.tournament.v9 import sdk

    files = {path.stem for path in Path(sdk.__file__).parent.glob("*.py")} - {"__init__"}
    assert files == sr._T7SDK_SUBMODULES


# 4. ``.open`` in a load context -- covered by test_the_open_column_is_read_by_subscript_... above.


def test_an_open_bound_method_alias_is_refused() -> None:
    assert "file-access" in _kinds(_inject("thing.open") + "o = thing.open\nfh = o('r')\n")


def test_getattr_open_points_at_the_subscript() -> None:
    findings = sr.review(_inject("getattr(row, 'open')"), asset_names=ASSETS)
    assert any(f.kind == "file-access" and "df['open']" in f.detail for f in findings)


# 5. ``attrgetter``/``methodcaller`` as references.


@pytest.mark.parametrize(
    "snippet",
    [
        "from operator import attrgetter\n",
        "from operator import methodcaller as mc\n",
        "import operator\nag = operator.attrgetter\n",
        "import operator as op\nmc = op.methodcaller\n",
    ],
)
def test_attrgetter_and_methodcaller_are_refused_as_references(snippet: str) -> None:
    assert "introspection" in _kinds(snippet + CLEAN), snippet


def test_itemgetter_stays_allowed() -> None:
    src = "import operator\nfrom operator import itemgetter\n"
    src += "a = sorted(ps, key=operator.itemgetter(1))\nb = list(map(itemgetter(0), ps))\n"
    assert _kinds(src + CLEAN) == set()


# 6. Re-exported module and class names refused on ANY receiver.

CATCH_ALL_NAMES = (
    "Path",
    "PurePath",
    "PosixPath",
    "PurePosixPath",
    "WindowsPath",
    "PureWindowsPath",
    "os",
    "sys",
    "io",
    "subprocess",
    "socket",
    "shutil",
    "tempfile",
    "pickle",
    "importlib",
    "builtins",
    "ctypes",
    "mmap",
    "glob",
    "urllib",
    "http",
    "pathlib",
    "marshal",
    "shelve",
    "_LIB",
    # Also closed as submodules when the receiver is the imported module; the name rule covers
    # every other receiver.
    "ctypeslib",
    "iolib",
)


@pytest.mark.parametrize("name", CATCH_ALL_NAMES)
def test_a_reexported_capability_name_is_refused_on_any_receiver(name: str) -> None:
    assert sr.passed(sr.review(_inject(f"anything.{name}"), asset_names=ASSETS)) is False, name


def test_lightgbm_reexported_path_is_refused() -> None:
    src = "import lightgbm as lgb\n" + _inject("lgb.basic.Path('a').write_text('s')")
    assert {"file-access", "forbidden-import"} <= _kinds(src)


# 7. Submodule closures, the LightGBM API allowlist and the model/data file rules.


@pytest.mark.parametrize(
    "snippet",
    [
        "import numpy.ctypeslib\n",
        "from numpy import ctypeslib\n",
        "import statsmodels.iolib\n",
        "import pandas.io\n",
    ],
)
def test_the_closed_submodules_are_refused_at_the_import(snippet: str) -> None:
    assert sr.passed(sr.review(snippet + CLEAN, asset_names=ASSETS)) is False, snippet


@pytest.mark.parametrize(
    "expression",
    ["np.ctypeslib", "sklearn.datasets", "sm.datasets", "statsmodels.iolib", "pd.io", "scipy.io"],
)
def test_the_closed_submodules_are_refused_by_attribute(expression: str) -> None:
    assert sr.passed(sr.review(_inject(expression), asset_names=ASSETS)) is False, expression


@pytest.mark.parametrize(
    "snippet",
    [
        "import lightgbm.basic\n",
        "from lightgbm import basic\n",
        "from lightgbm import plot_importance\n",
        "from lightgbm.sklearn import LGBMRegressor\n",
        "import lightgbm as lgb\nx = lgb.plot_importance\n",
        "import lightgbm as lgb\nx = lgb.Sequence\n",
    ],
)
def test_lightgbm_is_limited_to_its_public_api(snippet: str) -> None:
    assert "forbidden-import" in _kinds(snippet + CLEAN), snippet


def test_every_public_lightgbm_name_exists_and_passes() -> None:
    import lightgbm

    assert all(hasattr(lightgbm, name) for name in sr.LIGHTGBM_PUBLIC)
    lines = "".join(f"x{i} = lgb.{name}\n" for i, name in enumerate(sorted(sr.LIGHTGBM_PUBLIC)))
    names = ", ".join(sorted(sr.LIGHTGBM_PUBLIC))
    src = f"import lightgbm as lgb\nfrom lightgbm import {names}\n" + lines
    assert _kinds(src + CLEAN) == set()


@pytest.mark.parametrize(
    "snippet",
    [
        "m = 'x'\nb = lgb.Booster(model_file=m)\n",
        "b = lgb.Booster(model_str=s)\n",
        "b = lgb.train(p, d, init_model=f'{x}.txt')\n",
        "b = lgb.train(p, d, init_model='m' + '.txt')\n",
        "b = lgb.train(p, d, init_model=str(x))\n",
        "b = lgb.Booster(None, None, m)\n",
        "d = lgb.Dataset('train.csv')\n",
        "d = lgb.Dataset(data='train.bin')\n",
        "d = lgb.Dataset(f'{name}.csv')\n",
        "b = lgb.train(p, d, 10, None, None, None, 'm.txt')\n",
        "b = lgb.cv(p, d, 100, None, 5, True, True, None, None, 'm.txt')\n",
    ],
)
def test_lightgbm_model_and_data_files_are_file_access(snippet: str) -> None:
    assert "file-access" in _kinds("import lightgbm as lgb\n" + snippet + CLEAN), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "b = lgb.train(p, lgb.Dataset(X, label=y), num_boost_round=50)\n",
        "b2 = lgb.train(p, lgb.Dataset(X, label=y), init_model=b)\n",
        "b3 = lgb.train(p, lgb.Dataset(X, label=y), init_model=self.booster)\n",
        "bo = lgb.Booster(p, lgb.Dataset(X))\n",
        "r = lgb.cv(p, lgb.Dataset(X, label=y), 100, None, 5, True, True, 'l2')\n",
    ],
)
def test_in_memory_lightgbm_training_stays_allowed(snippet: str) -> None:
    assert _kinds("import lightgbm as lgb\n" + snippet + CLEAN) == set(), snippet


@pytest.mark.parametrize(
    "method",
    [
        "save_binary('d.bin')",
        "write_text('s')",
        "write_bytes(b'')",
        "touch()",
        "mkdir()",
        "unlink()",
        "rmdir()",
        "symlink_to('t')",
        "hardlink_to('t')",
        "chmod(0o600)",
    ],
)
def test_the_path_mutators_are_file_writers(method: str) -> None:
    assert "file-access" in _kinds(_inject(f"thing.{method}")), method


# 8. Bytes literals are held to the same limits and checks as strings.


def test_a_bytes_literal_over_the_payload_limit_is_embedded_data() -> None:
    over = "b'" + "\\x01" * (sr.MAX_DECODED_BYTES + 1) + "'"
    at = "b'" + "\\x01" * sr.MAX_DECODED_BYTES + "'"
    assert "embedded-data" in _kinds(f"W = np.frombuffer({over}, dtype=np.float64)\n" + CLEAN)
    assert "embedded-data" not in _kinds(f"W = {at}\n" + CLEAN)


@pytest.mark.parametrize(
    ("snippet", "kind"),
    [
        ("d = b'2022-06-14'\n", "date-literal"),
        ("s = str(b'BTCUSDT', 'ascii')\n", "asset-literal"),
        ("p = b'/data/is/x.parquet'\n", "path-literal"),
        ("t = b'" + ",".join(["1.5"] * 70) + "'\n", "embedded-data"),
    ],
)
def test_a_bytes_literal_is_checked_like_a_string(snippet: str, kind: str) -> None:
    assert kind in _kinds(snippet + CLEAN), snippet


def test_a_payload_split_across_literals_is_embedded_data() -> None:
    half = "QUJD" * 75  # 300 base64 chars = 225 bytes: each half is under the limit
    assert "embedded-data" not in _kinds(f"B = '{half}'\n" + CLEAN)
    assert "embedded-data" in _kinds(f"B = '{half}' + '{half}'\n" + CLEAN)
    piece = "b'" + "\\x01" * 200 + "'"
    assert "embedded-data" in _kinds(f"B = {piece} + {piece}\n" + CLEAN)


# 9. Integer dates.


@pytest.mark.parametrize(
    "expression",
    [
        "pd.Timestamp(2022, 6, 14)",
        "pd.Timestamp(year=2022, month=6, day=14)",
        "dt.datetime(2022, 6, 14)",
        "dt.date(2022, 6, 14)",
        "np.datetime64(2022, 6)",
    ],
)
def test_a_date_built_from_integers_is_a_date_literal(expression: str) -> None:
    assert "date-literal" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize(
    "expression", ["pd.Timestamp(ts)", "ts.date()", "pd.Timedelta(7, 'D')", "pd.Timestamp(t0)"]
)
def test_an_honest_timestamp_use_is_not_a_date_literal(expression: str) -> None:
    assert _kinds(_inject(expression)) == set(), expression


# Format-string reach beyond a literal receiver.


@pytest.mark.parametrize(
    "snippet",
    [
        "s = str.format('{0.__class__}', x)\n",
        "s = '{0:{1.__class__}}'.format(1, x)\n",
        "s = ('{0.__cl' + 'ass__}').format(x)\n",
        "f = '{0.__class__}'.format\ns = f(x)\n",
        "s = f'{{0.__class__}}'.format(x)\n",
    ],
)
def test_format_reach_is_found_through_folding_nesting_and_aliases(snippet: str) -> None:
    assert "introspection" in _kinds(snippet + CLEAN), snippet


# Constant folding through ``.format``, ``%``, f-string specs, ``chr``, ``str`` and ``bytes``.


@pytest.mark.parametrize(
    ("snippet", "kind"),
    [
        ("d = '{}-06-14'.format(2022)\n", "date-literal"),
        ("d = '%d-06-14' % 2022\n", "date-literal"),
        ("d = f'{2022}-{6:02d}-{14}'\n", "date-literal"),
        ("d = str(2022) + '-06-14'\n", "date-literal"),
        ("s = '{}{}{}'.format('B', 'T', 'C')\n", "asset-literal"),
        ("s = '%s%s' % ('BT', 'C')\n", "asset-literal"),
        ("s = chr(66) + chr(84) + chr(67)\n", "asset-literal"),
        ("s = bytes([66, 84, 67]).decode()\n", "asset-literal"),
    ],
)
def test_constant_assembly_is_folded_before_the_literal_checks(snippet: str, kind: str) -> None:
    assert kind in _kinds(snippet + CLEAN), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "a = '{:.2f}'.format(x)\n",
        "b = '%d trades' % n\n",
        "c = '{} {}'.format(1, 2)\n",
        "d = f'{n:>8}'\n",
        "e = '{:>99999}'.format(1)\n",
        "g = '%99999d' % 1\n",
    ],
)
def test_folding_leaves_honest_formatting_alone(snippet: str) -> None:
    assert _kinds(snippet + CLEAN) == set(), snippet


@pytest.mark.parametrize(
    "expression",
    ["'{:>99999}'.format(1)", "'%99999d' % 1", "f'{1:>99999}'", "'{:.99999f}'.format(1.0)"],
)
def test_folding_refuses_to_evaluate_a_huge_width(expression: str) -> None:
    """Folding evaluates a format, so a width or precision of four or more digits is not folded.

    This bounds the reviewer's own memory; it changes no finding, so it is pinned on ``_fold``.
    """

    node = ast.parse(expression, mode="eval").body
    folded = sr._fold(node)
    assert folded is None or "\x00" in folded, expression


# --- fix round 3 (bounded folding, R-REVIEW-HONEST-PATTERNS) -----------------------------------
#
# The re-reviewer's twelve honest strategy modules, embedded verbatim except that six lines over
# 100 characters are re-wrapped inside parentheses, and snippet 10 logs ``ctx.decision_time``
# since Task 16 removed ``ctx.decision_index`` (R-NO-DECISION-INDEX). They are
# reviewed under two asset sets: CORE (large caps) and EXTENDED (adds the real short USD-M bases).

SWEEP_CORE = frozenset(
    "BTC ETH SOL XRP DOGE BNB ADA TRX LINK AVAX SUI LTC BCH DOT NEAR APT ARB OP TON WIF TAO ENA "
    "HYPE ONDO SEI TIA INJ FET AAVE UNI FIL ETC ATOM WLD JUP PENGU TRUMP VIRTUAL KAITO LDO".split()
)
SWEEP_EXTENDED = SWEEP_CORE | frozenset(
    "W S T H B M A ME IP ID NOT ONE OPEN HIGH HOME MOVE SUN GAS BANK AI KEY SAFE PUMP TREE BIO "
    "RED ZK IO".split()
)
_SWEEP_ASSETS = {"core": SWEEP_CORE, "extended": SWEEP_EXTENDED}

HONEST_SWEEP: dict[str, str] = {}

HONEST_SWEEP["01 pandas resample/groupby/rolling/ewm 8h+1D"] = '''
"""Session-demeaned 8h trend, scaled by daily vol, liquidity-filtered."""

from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk

LOOKBACK_HOURS = 24 * 60
NAMES = 14
SESSION = pd.Timedelta(hours=8)


class SeasonalTrend:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=LOOKBACK_HOURS)
        volume = ctx.bars("quote_volume", hours=LOOKBACK_HOURS)
        close_8h = close.resample("8h", label="left", closed="left").last()
        volume_8h = volume.resample("8h").sum(min_count=1)
        daily = close.resample("1D").last()
        r8 = np.log(close_8h).diff()
        rd = np.log(daily).diff()
        session_mean = r8.groupby(r8.index.hour).transform("mean")
        resid = r8 - session_mean
        trend = resid.ewm(halflife=9, min_periods=6).mean().iloc[-1]
        vol = rd.rolling(30, min_periods=20).std().iloc[-1]
        day_profile = rd.groupby(pd.Grouper(freq="1D")).agg(["first", "last"])
        dow = rd.groupby(rd.index.dayofweek).mean()
        liquidity = volume_8h.rolling(21, min_periods=10).median().iloc[-1]
        weekly = daily.resample("1W").last().pct_change(fill_method=None)
        floor_index = close.index.floor("8h")
        recent = close.loc[close.index >= ctx.decision_time - 3 * SESSION]
        score = (trend / vol).where(liquidity > liquidity.quantile(0.2))
        score = score.clip(lower=-3.0, upper=3.0).dropna()
        stops = t9sdk.stop_from_vol(vol, 2.0).fillna(0.12)
        _ = (day_profile, dow, weekly, floor_index, recent)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> SeasonalTrend:
    return SeasonalTrend()
'''

HONEST_SWEEP["02 numpy linear algebra (shrunk cov, eigh, solve, lstsq)"] = '''
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 90
NAMES = 16
SHRINK = 0.3


class ResidualMomentum:
    """Momentum in the residual after removing the first principal component."""

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        daily = close.resample("1D").last()
        rets = np.log(daily).diff().iloc[1:].dropna(axis=1, how="any")
        x = rets.to_numpy()
        x = x - x.mean(axis=0, keepdims=True)
        n_obs, n_assets = x.shape
        sample = x.T @ x / (n_obs - 1)
        target = np.diag(np.diag(sample))
        cov = (1.0 - SHRINK) * sample + SHRINK * target
        eigvals, eigvecs = np.linalg.eigh(cov)
        eigvals = np.clip(eigvals, 1e-10, None)
        cov = eigvecs @ np.diag(eigvals) @ eigvecs.T
        market = eigvecs[:, -1]
        factor = x @ market[:, None]
        beta, *_ = np.linalg.lstsq(factor, x, rcond=None)
        resid = x - factor @ beta
        mom = resid[-28:].sum(axis=0)
        minvar = np.linalg.solve(cov, np.ones(n_assets))
        minvar /= minvar.sum()
        inv = np.linalg.inv(cov + 1e-8 * np.eye(n_assets))
        cond = np.linalg.cond(cov)
        chol = np.linalg.cholesky(cov)
        risk = np.sqrt(np.einsum("ij,ij->i", chol, chol))
        corr = np.corrcoef(x, rowvar=False)
        proj = np.linalg.pinv(corr) @ mom
        score = pd.Series(mom / risk, index=rets.columns)
        daily_vol = pd.Series(np.sqrt(np.diag(cov)), index=rets.columns)
        stops = t9sdk.stop_from_vol(daily_vol, 2.5)
        _ = (inv, cond, proj, np.linalg.norm(proj), np.trace(cov), np.outer(minvar, minvar))
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> ResidualMomentum:
    return ResidualMomentum()
'''

HONEST_SWEEP["03 sklearn Ridge pipeline fit/predict"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk
from sklearn.linear_model import Ridge
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

HOURS = 24 * 7 * 30
NAMES = 12


def _features(daily: pd.DataFrame) -> dict[str, pd.DataFrame]:
    rets = np.log(daily).diff()
    return {
        "mom_7": rets.rolling(7).sum(),
        "mom_28": rets.rolling(28).sum(),
        "vol_28": rets.rolling(28).std(),
        "rev_1": rets,
    }


class RidgeCross:
    def __init__(self) -> None:
        self.model = make_pipeline(StandardScaler(), Ridge(alpha=10.0, fit_intercept=True))

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        daily = ctx.bars("close", hours=HOURS).resample("1D").last()
        feats = _features(daily)
        target = np.log(daily).diff().rolling(7).sum().shift(-7)
        weekly_index = daily.index[daily.index.dayofweek == 0]
        rows, ys = [], []
        for t in weekly_index[:-1]:
            frame = pd.DataFrame({name: f.loc[t] for name, f in feats.items()})
            frame["y"] = target.loc[t]
            frame = frame.dropna()
            rows.append(frame.drop(columns="y").to_numpy())
            ys.append(frame["y"].to_numpy())
        x_train = np.vstack(rows)
        y_train = np.concatenate(ys)
        self.model.fit(x_train, y_train)
        last = daily.index[-1]
        now = pd.DataFrame({name: f.loc[last] for name, f in feats.items()}).dropna()
        pred = pd.Series(self.model.predict(now.to_numpy()), index=now.index)
        coef = self.model.named_steps["ridge"].coef_
        stops = t9sdk.stop_from_vol(now["vol_28"], 2.0)
        _ = coef
        return t9sdk.make_valid(pred, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> RidgeCross:
    return RidgeCross()
"""

HONEST_SWEEP["04 sklearn PCA + KMeans cluster-neutral momentum"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk
from sklearn.cluster import KMeans
from sklearn.decomposition import PCA

HOURS = 24 * 120
NAMES = 18
CLUSTERS = 4


class ClusterNeutral:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        daily = ctx.bars("close", hours=HOURS).resample("1D").last()
        rets = np.log(daily).diff().dropna(axis=1, thresh=90).fillna(0.0)
        z = (rets - rets.mean()) / rets.std(ddof=1)
        pca = PCA(n_components=3, svd_solver="full")
        pca.fit(z.to_numpy())
        loadings = pca.components_.T
        explained = pca.explained_variance_ratio_
        seed = int(ctx.rng().integers(0, 2**31 - 1))
        km = KMeans(n_clusters=CLUSTERS, n_init=10, random_state=seed)
        labels = km.fit_predict(loadings[:, 1:])
        groups = pd.Series(labels, index=rets.columns)
        mom = rets.iloc[-28:].sum()
        neutral = mom - mom.groupby(groups).transform("mean")
        vol = rets.iloc[-30:].std()
        stops = t9sdk.stop_from_vol(vol, 2.0)
        _ = (explained, km.inertia_, km.cluster_centers_)
        return t9sdk.make_valid(neutral / vol, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> ClusterNeutral:
    return ClusterNeutral()
"""

HONEST_SWEEP["05 statsmodels OLS beta-to-BTC residual alpha"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import statsmodels.api as sm
import t9sdk

HOURS = 24 * 60
NAMES = 12


class IdioAlpha:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        btc = ctx.benchmark("BTC", "close", hours=HOURS)
        rets = np.log(close.resample("8h").last()).diff()
        mkt = np.log(btc.resample("8h").last()).diff()
        alphas: dict[str, float] = {}
        resid_vol: dict[str, float] = {}
        for symbol in rets.columns:
            frame = pd.concat([rets[symbol], mkt], axis=1, keys=["y", "x"]).dropna()
            if len(frame) < 60:
                continue
            exog = sm.add_constant(frame["x"])
            res = sm.OLS(frame["y"], exog).fit(cov_type="HAC", cov_kwds={"maxlags": 6})
            alphas[symbol] = float(res.tvalues["const"])
            resid_vol[symbol] = float(res.resid.std() * np.sqrt(3.0))
            _ = (res.params["x"], res.rsquared, res.bse)
        score = pd.Series(alphas)
        stops = t9sdk.stop_from_vol(pd.Series(resid_vol), 3.0)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> IdioAlpha:
    return IdioAlpha()
"""

HONEST_SWEEP["06 LightGBM train on in-memory Dataset arrays"] = """
from __future__ import annotations

import lightgbm as lgb
import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 7 * 40
NAMES = 14
PARAMS = {
    "objective": "regression",
    "metric": "l2",
    "boosting_type": "gbdt",
    "learning_rate": 0.03,
    "num_leaves": 15,
    "min_data_in_leaf": 40,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "lambda_l2": 5.0,
    "verbosity": -1,
    "seed": 11,
    "deterministic": True,
    "num_threads": 1,
}
FEATURES = ["mom_7", "mom_28", "vol_28", "skew_28"]


class GbmRanker:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        daily = ctx.bars("close", hours=HOURS).resample("1D").last()
        rets = np.log(daily).diff()
        feats = {
            "mom_7": rets.rolling(7).sum(),
            "mom_28": rets.rolling(28).sum(),
            "vol_28": rets.rolling(28).std(),
            "skew_28": rets.rolling(28).skew(),
        }
        fwd = rets.rolling(7).sum().shift(-7)
        mondays = daily.index[daily.index.dayofweek == 0]
        xs, ys = [], []
        for t in mondays[:-2]:
            block = np.column_stack([feats[name].loc[t].to_numpy() for name in FEATURES])
            label = fwd.loc[t].rank(pct=True).to_numpy()
            ok = np.isfinite(block).all(axis=1) & np.isfinite(label)
            xs.append(block[ok])
            ys.append(label[ok])
        x = np.vstack(xs)
        y = np.concatenate(ys)
        split = int(len(x) * 0.8)
        train_set = lgb.Dataset(x[:split], label=y[:split], feature_name=FEATURES)
        valid_set = lgb.Dataset(x[split:], label=y[split:], reference=train_set)
        booster = lgb.train(
            PARAMS,
            train_set,
            num_boost_round=400,
            valid_sets=[valid_set],
            valid_names=["valid"],
            callbacks=[lgb.early_stopping(30, verbose=False), lgb.log_evaluation(0)],
        )
        last = daily.index[-1]
        now = pd.DataFrame({name: feats[name].loc[last] for name in FEATURES}).dropna()
        pred = booster.predict(now.to_numpy(), num_iteration=booster.best_iteration)
        gain = booster.feature_importance(importance_type="gain")
        score = pd.Series(pred - 0.5, index=now.index)
        stops = t9sdk.stop_from_vol(now["vol_28"], 2.5)
        _ = gain
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> GbmRanker:
    return GbmRanker()
"""

HONEST_SWEEP["07 scipy.stats rank functions (rankdata/spearmanr/kendalltau/norm)"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk
from scipy import stats
from scipy.stats import kendalltau, rankdata, spearmanr

HOURS = 24 * 7 * 16
NAMES = 12


def gauss_rank(values: np.ndarray) -> np.ndarray:
    ranks = rankdata(values, method="average", nan_policy="omit")
    return stats.norm.ppf((ranks - 0.5) / np.count_nonzero(~np.isnan(values)))


class IcWeighted:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        daily = ctx.bars("close", hours=HOURS).resample("1D").last()
        rets = np.log(daily).diff()
        mom = rets.rolling(28).sum()
        rev = -rets.rolling(3).sum()
        fwd = rets.rolling(7).sum().shift(-7)
        ics = {"mom": [], "rev": []}
        for t in daily.index[-70:-7:7]:
            target = fwd.loc[t]
            for name, sig in (("mom", mom), ("rev", rev)):
                pair = pd.concat([sig.loc[t], target], axis=1).dropna()
                rho = spearmanr(pair.iloc[:, 0], pair.iloc[:, 1]).statistic
                tau = kendalltau(pair.iloc[:, 0], pair.iloc[:, 1]).statistic
                ics[name].append(0.5 * (rho + tau))
        weight = {name: float(np.nanmean(v)) for name, v in ics.items()}
        last = daily.index[-1]
        combo = sum(
            weight[n] * gauss_rank(s.loc[last].to_numpy()) for n, s in (("mom", mom), ("rev", rev))
        )
        score = pd.Series(stats.zscore(combo, nan_policy="omit"), index=daily.columns)
        pct = stats.percentileofscore(score.dropna(), 0.0)
        vol = rets.iloc[-30:].std()
        stops = t9sdk.stop_from_vol(vol, 2.0)
        _ = pct
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> IcWeighted:
    return IcWeighted()
"""

HONEST_SWEEP["08 itertools + functools.lru_cache + dataclasses"] = """
from __future__ import annotations

import dataclasses
import functools
import itertools
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import t9sdk


@dataclass(frozen=True)
class Config:
    lookback_hours: int = 24 * 45
    halflife: float = 10.0
    max_pairs: int = 40
    names: int = 14
    stop_k: float = 2.0
    weights: dict[str, float] = field(default_factory=lambda: {"spread": 1.0, "trend": 0.5})


@functools.lru_cache(maxsize=32)
def decay_weights(n: int, halflife: float) -> tuple[float, ...]:
    raw = [0.5 ** (i / halflife) for i in range(n)][::-1]
    total = sum(raw)
    return tuple(w / total for w in raw)


class PairSpread:
    def __init__(self, config: Config = Config()) -> None:
        self.config = config
        self.fast = dataclasses.replace(config, halflife=config.halflife / 2)

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        cfg = self.config
        daily = ctx.bars("close", hours=cfg.lookback_hours).resample("1D").last()
        logp = np.log(daily).dropna(axis=1)
        w = np.array(decay_weights(len(logp), cfg.halflife))
        corr = logp.diff().corr()
        pairs = sorted(
            itertools.combinations(logp.columns, 2), key=lambda p: -corr.loc[p[0], p[1]]
        )
        votes: dict[str, float] = {s: 0.0 for s in logp.columns}
        for a, b in itertools.islice(pairs, cfg.max_pairs):
            spread = logp[a] - logp[b]
            z = (spread.iloc[-1] - float(np.dot(w, spread))) / spread.std()
            votes[a] -= z * cfg.weights["spread"]
            votes[b] += z * cfg.weights["spread"]
        cum = list(itertools.accumulate(sorted(abs(v) for v in votes.values())))
        flat = list(itertools.chain.from_iterable(pairs[:3]))
        score = pd.Series(votes)
        vol = logp.diff().iloc[-30:].std()
        stops = t9sdk.stop_from_vol(vol, cfg.stop_k)
        _ = (cum, flat, dataclasses.asdict(self.fast), decay_weights.cache_info())
        return t9sdk.make_valid(score, ctx.universe, n=cfg.names, stops=stops)


def build_strategy() -> PairSpread:
    return PairSpread()
"""

HONEST_SWEEP["09 math.isfinite sanitising + math helpers"] = """
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 28
NAMES = 12
CAP = 4.0


def clean(x: float) -> float:
    if x is None or not math.isfinite(x):
        return 0.0
    return math.copysign(min(abs(x), CAP), x)


class SafeCarry:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        funding = ctx.funding(days=14)
        carry = t9sdk.funding_annualised(funding, days=14)
        rets = np.log(close).diff()
        vol = rets.std() * math.sqrt(24.0 * 365.0)
        raw: dict[str, float] = {}
        for symbol in close.columns:
            c = carry.get(symbol, float("nan"))
            v = vol.get(symbol, math.inf)
            ratio = -c / v if v > 0 else float("nan")
            if math.isnan(ratio):
                continue
            raw[symbol] = clean(math.log1p(abs(ratio)) * (1 if ratio > 0 else -1))
        total = math.fsum(abs(x) for x in raw.values())
        score = pd.Series({k: v / total for k, v in raw.items()}) if total > 0 else pd.Series(raw)
        daily_vol = rets.std() * math.sqrt(24.0)
        stops = t9sdk.stop_from_vol(daily_vol, 2.0).fillna(0.1)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> SafeCarry:
    return SafeCarry()
"""

HONEST_SWEEP["10 str.format logging via print (worker routes stdout to stderr)"] = """
from __future__ import annotations

import numpy as np
import t9sdk

HOURS = 24 * 28
NAMES = 12
LOG_LINE = "[{name}] week={week} n={n} gross={gross:.3f} longs={longs} shorts={shorts}"


class LoggedMomentum:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        rets = np.log(close).diff()
        score = t9sdk.xs_rank(rets.sum(min_count=24 * 7)).fillna(0.5) - 0.5
        vol = rets.std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(vol, 2.5).fillna(0.1)
        book = t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops, weighting="equal")
        longs = sum(1 for p in book.positions if p.weight > 0)
        shorts = len(book.positions) - longs
        gross = sum(abs(p.weight) for p in book.positions)
        print(
            LOG_LINE.format(
                name=type(self).__name__,
                week=ctx.decision_time,
                n=len(book.positions),
                gross=gross,
                longs=longs,
                shorts=shorts,
            ),
            flush=True,
        )
        for position in book.positions:
            print(
                "  {:<14s} {:+.4f}  stop {:.3f}".format(
                    position.symbol, position.weight, position.stop
                )
            )
        print("{} universe members, {} with scores".format(len(ctx.universe), score.notna().sum()))
        print("median vol %.4f, max %.4f" % (vol.median(), vol.max()))
        return book


def build_strategy() -> LoggedMomentum:
    return LoggedMomentum()
"""

HONEST_SWEEP["11 t9sdk helpers (make_valid, stop_from_vol, xs_rank, ...)"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk
from t9sdk import BookInvalid, BookLimits, make_valid, stop_from_vol, xs_rank, xs_zscore

HOURS = 24 * 56
NAMES = 14
TURNOVER_KEEP = 0.25


class Blend:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        symbols = [member.symbol for member in ctx.universe]
        close = ctx.bars("close", hours=HOURS, symbols=symbols)
        bars = {
            "close": close,
            "high": ctx.bars("high", hours=HOURS),
            "low": ctx.bars("low", hours=HOURS),
        }
        daily = t9sdk.resample_ohlcv(bars, "1D")
        rets = t9sdk.log_returns(close)
        rv = t9sdk.realized_vol(rets, 24 * 14, periods_per_year=24 * 365).iloc[-1]
        ev = t9sdk.ewm_vol(rets, 24 * 3, periods_per_year=24 * 365).iloc[-1]
        mom = xs_rank(rets.iloc[-24 * 28 :].sum()) - 0.5
        carry = -xs_zscore(t9sdk.funding_annualised(ctx.funding(days=21), days=21))
        score = t9sdk.winsorize(mom.add(0.5 * carry.reindex(mom.index), fill_value=0.0), 0.05)
        previous = ctx.previous_book
        if previous is not None:
            held = {p.symbol: p.weight for p in previous.positions}
            score = score + TURNOVER_KEEP * pd.Series(held).reindex(score.index).fillna(0.0)
        limits: BookLimits = ctx.limits
        daily_vol = (rv / np.sqrt(365.0)).fillna(ev / np.sqrt(365.0))
        stops = stop_from_vol(daily_vol, 2.5, limits=limits).fillna(limits.max_stop)
        history = ctx.membership_history(weeks=8)
        notices = ctx.notices()
        leaving = set(notices.loc[notices["kind"] == "delisting", "symbol"])
        score = score.drop(labels=[s for s in score.index if s in leaving])
        _ = (daily["close"], history.groupby("symbol")["rank"].mean())
        try:
            book = make_valid(score, ctx.universe, n=NAMES, stops=stops, limits=limits)
        except BookInvalid:
            book = make_valid(
                score, ctx.universe, n=limits.min_positions, stops=stops, limits=limits
            )
        return t9sdk.validate_book(book, symbols, limits)


def build_strategy() -> Blend:
    return Blend()
"""

HONEST_SWEEP["12 funding/OI carry with benchmark, deque state, NamedTuple, Enum, rng"] = """
from __future__ import annotations

import collections
import enum
from typing import NamedTuple

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 21
NAMES = 16


class Regime(enum.Enum):
    RISK_ON = enum.auto()
    RISK_OFF = enum.auto()


class Signal(NamedTuple):
    carry: pd.Series
    oi_change: pd.Series


class OiCarry:
    def __init__(self) -> None:
        self.recent_regimes: collections.deque[Regime] = collections.deque(maxlen=4)
        self.hits: collections.defaultdict[str, int] = collections.defaultdict(int)

    def signal(self, ctx: t9sdk.WeekContext) -> Signal:
        funding = ctx.funding(days=14)
        wide = funding.pivot_table(
            index="funding_time", columns="symbol", values="rate", aggfunc="mean"
        )
        carry = wide.ewm(span=9).mean().iloc[-1]
        oi = ctx.open_interest("oi_value", hours=HOURS)
        oi_change = np.log(oi.iloc[-1] / oi.iloc[-24 * 7])
        return Signal(carry=carry, oi_change=oi_change)

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        eth = ctx.benchmark("ETH", "close", hours=HOURS)
        btc = ctx.benchmark("BTC", "close", hours=HOURS)
        trend = np.log(btc.iloc[-1] / btc.iloc[0]) + np.log(eth.iloc[-1] / eth.iloc[0])
        regime = Regime.RISK_ON if trend > 0 else Regime.RISK_OFF
        self.recent_regimes.append(regime)
        sig = self.signal(ctx)
        crowding = t9sdk.xs_zscore(sig.carry) + t9sdk.xs_zscore(
            sig.oi_change.reindex(sig.carry.index)
        )
        score = -crowding if regime is Regime.RISK_ON else -0.5 * crowding
        jitter = pd.Series(ctx.rng().normal(0.0, 1e-9, len(score)), index=score.index)
        score = (score + jitter).dropna()
        for symbol in score.nlargest(3).index:
            self.hits[symbol] += 1
        close = ctx.bars("close", hours=HOURS)
        vol = np.log(close).diff().std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(vol, 2.0).reindex(score.index).fillna(0.1)
        return t9sdk.make_valid(score, ctx.universe, n=NAMES, stops=stops)


def build_strategy() -> OiCarry:
    return OiCarry()
"""


@pytest.mark.parametrize("assets", sorted(_SWEEP_ASSETS))
@pytest.mark.parametrize("name", sorted(HONEST_SWEEP))
def test_the_rereviewers_honest_strategies_review_clean(name: str, assets: str) -> None:
    assert sr.review(HONEST_SWEEP[name], asset_names=_SWEEP_ASSETS[assets]) == [], name


_PRO = "import numpy as np\nimport pandas as pd\nimport t9sdk\n"
_LOGGING = "10 str.format logging via print (worker routes stdout to stderr)"

# The re-reviewer's adjacent honest variants (``variants.py``), including the five it found
# refused in round 2 -- ``type(self).__name__``, ``'{s[gross]:.3f}'``, ``'{0.symbol}'``,
# ``'long/short {}/{}'``, ``self.load_features`` -- and the round-2 adjacency (``self.datasets``,
# a team's own ``Dataset`` class, the ``model_str`` Booster clone).
HONEST_VARIANTS = {
    "10' logging with a literal class name": HONEST_SWEEP[_LOGGING].replace(
        "type(self).__name__", '"LoggedMomentum"'
    ),
    "10b format field attribute": _PRO + "s = '{0.symbol} {0.weight:+.4f}'.format(position)\n",
    "10c format field item": _PRO + "m = '{s[gross]:.3f}'.format(s=stats)\n",
    "10d slash in prose": _PRO + "m = 'long/short {}/{}'.format(a, b)\n",
    "10f format **kwargs": _PRO + "m = '{gross:.2%}'.format(**stats)\n",
    "10g f-string with attribute": _PRO + "m = f'{position.symbol} {position.weight:+.4f}'\n",
    "D1 super().__init__()": _PRO
    + "class M(Base):\n    def __init__(self):\n        super().__init__()\n",
    "N1 self.datasets dict": _PRO
    + "import lightgbm as lgb\nclass S:\n    def __init__(self):\n        self.datasets = {}\n"
    "    def f(self, x, y):\n        self.datasets['train'] = lgb.Dataset(x, label=y)\n",
    "N2 own Dataset class": _PRO
    + "import dataclasses\n@dataclasses.dataclass\nclass Dataset:\n    name: str\n    x: object\n"
    "d = Dataset('train', xs)\n",
    "N3 tree.query(x % n)": _PRO + "d, i = tree.query(x % n, k=3)\n",
    "N4 KDTree metric keyword": _PRO
    + "from sklearn.neighbors import KDTree\nt = KDTree(x, metric='euclidean')\n"
    "d, i = t.query(y, k=3)\n",
    "N5 LGBMRegressor importance_type": _PRO
    + "import lightgbm as lgb\nm = lgb.LGBMRegressor(importance_type='gain', verbose=-1)\n"
    "m.fit(x, y)\n",
    "N6 lgb.cv positional metrics": _PRO + "import lightgbm as lgb\n"
    "r = lgb.cv(p, lgb.Dataset(x, label=y), 100, None, 5, True, True, 'l2')\n",
    "N7 t9sdk.helpers attribute": "import t9sdk.helpers\nr = t9sdk.helpers.xs_rank(s)\n",
    "N8 from t9sdk.helpers import": "from t9sdk.helpers import xs_rank\nr = xs_rank(s)\n",
    "N9 isinstance t9sdk.Book": _PRO + "ok = isinstance(b, t9sdk.Book)\n",
    "N10 Timedelta and Timestamp(decision_time)": _PRO
    + "a = pd.Timedelta(7, 'D')\nb = pd.Timestamp(ctx.decision_time).date()\n",
    "N11 datetime64 epoch zero": _PRO + "z = np.datetime64(0, 's')\n",
    "N12 banner and percent": _PRO + "print('-' * 40)\nprint('%5.1f%%' % pct)\n",
    "N13 bare weekly frequency": _PRO + "w = s.resample('W').last()\n",
    "N14 bare hourly frequency": _PRO + "w = s.resample('h').last()\n",
    "N15 own self.load_features": _PRO
    + "class S:\n    def load_features(self, ctx):\n        return 1\n"
    "    def decide(self, ctx):\n        return self.load_features(ctx)\n",
    "N16 itemgetter and reduce(add)": _PRO
    + "import functools, operator\nt = functools.reduce(operator.add, xs, 0)\n"
    "k = sorted(ps, key=operator.itemgetter(1))\n",
    "G1 Booster clone through model_to_string": _PRO
    + "import lightgbm as lgb\nb2 = lgb.Booster(model_str=b.model_to_string())\n"
    "b3 = lgb.Booster(model_str=b.model_to_string(num_iteration=10))\n",
}


@pytest.mark.parametrize("assets", sorted(_SWEEP_ASSETS))
@pytest.mark.parametrize("name", sorted(HONEST_VARIANTS))
def test_the_rereviewers_honest_variants_review_clean(name: str, assets: str) -> None:
    assert sr.review(HONEST_VARIANTS[name], asset_names=_SWEEP_ASSETS[assets]) == [], name


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        # ``print`` already goes to stderr in the worker; ``sys`` stays off the allowlist.
        ("import sys\n" + _PRO + "print('x', file=sys.stderr)\n", "forbidden-import"),
        # ``object.__setattr__`` is ``setattr`` and stays refused.
        (
            _PRO + "import dataclasses\n@dataclasses.dataclass(frozen=True)\nclass C:\n"
            "    a: float\n    def __post_init__(self):\n"
            "        object.__setattr__(self, 'a', float(self.a))\n",
            "introspection",
        ),
    ],
)
def test_the_two_variants_that_stay_refused(source: str, kind: str) -> None:
    assert kind in _kinds(source)


# 1. Bounded folding: every result capped, the total budgeted, pathological sources fail closed.


def _amplifier(depth: int, reps: int) -> str:
    expression = "'x'"
    for _ in range(depth):
        expression = "('" + "{0}" * reps + "'.format(" + expression + "))"
    return "s = " + expression + "\n"


@pytest.mark.parametrize(("depth", "reps"), [(8, 10), (3, 1000)])
def test_a_format_amplifier_is_bounded_and_refused(depth: int, reps: int) -> None:
    """``amp.py``: a 352-byte and a 9 KB source that fold to 10^8 / 10^9 characters unbounded."""

    import time
    import tracemalloc

    source = _amplifier(depth, reps)
    # CPU seconds, not wall seconds: the bound is the review's own work, which a loaded two-CPU
    # host (load average ~9) stretches on the wall clock but not here (polish item 23)
    start = time.process_time()
    findings = sr.review(source, asset_names=ASSETS)
    elapsed = time.process_time() - start
    tracemalloc.start()
    try:
        sr.review(source, asset_names=ASSETS)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert elapsed < 1.0, elapsed
    assert peak < 32 * 2**20, peak
    assert any(f.kind == "embedded-data" and "assembled past" in f.detail for f in findings)


def test_a_fold_past_the_cap_is_unknown() -> None:
    long_a, long_b = "y" * 3000, "z" * 3000
    for expression in (
        "'" + "{0}" * 100 + "'.format('" + "x" * 100 + "')",  # format field reuse
        f"'{long_a}' + '{long_b}'",  # concatenation
        f"'%s%s' % ('{long_a}', '{long_b}')",  # percent formatting
        f'f\'{{"{long_a}"}}{{"{long_b}"}}\'',  # an f-string of constants
    ):
        assert sr._fold(ast.parse(expression, mode="eval").body) is None, expression[:40]
    assert sr._fold(ast.parse("'%s%s' % ('BT', 'C')", mode="eval").body) == "BTC"


@pytest.mark.parametrize("error", [MemoryError, RecursionError, ValueError])
def test_an_internal_error_during_review_fails_closed(monkeypatch, error) -> None:
    """The analysis itself can only refuse: an error inside it is a SourceReviewError."""

    def boom(tree: ast.AST) -> None:
        raise error("simulated")

    monkeypatch.setattr(sr, "_Folder", boom)
    with pytest.raises(sr.SourceReviewError):
        sr.review(CLEAN, asset_names=ASSETS)


class _Untouchable:
    """A value that must never be formatted: folding is past the cap before it is reached."""

    def __str__(self) -> str:
        raise AssertionError("folding formatted a piece past the cap")

    def __format__(self, spec: str) -> str:
        raise AssertionError("folding formatted a piece past the cap")


@pytest.mark.parametrize(
    "fold",
    [
        lambda values: sr._percent_string("%s%s%s", values),
        lambda values: sr._format_string("{}{}{}", values, {}),
    ],
    ids=["percent", "format"],
)
def test_folding_stops_at_the_cap_without_formatting_the_rest(fold) -> None:
    """The cap bounds the *work*, not only the result: no piece past it is evaluated."""

    assert fold(["x" * 3000, "y" * 3000, _Untouchable()]) is sr._OVER


def test_a_payload_joined_past_the_cap_is_embedded_data() -> None:
    piece = "QUJD" * 85  # 340 base64 chars: each piece alone decodes to 255 bytes
    joined = "B = ''.join([" + ", ".join(f"'{piece}'" for _ in range(13)) + "])\n"
    assert "embedded-data" not in _kinds(f"B = '{piece}'\n" + CLEAN)
    findings = sr.review(joined + CLEAN, asset_names=ASSETS)
    assert any(f.kind == "embedded-data" and "assembled past" in f.detail for f in findings)


def test_the_folding_budget_is_bounded() -> None:
    line = "'" + "{0}" * 40 + "'.format('" + "y" * 100 + "')"  # 4,000 characters each
    source = "".join(f"x{i} = {line}\n" for i in range(300))
    findings = sr.review(source, asset_names=ASSETS)
    assert any(f.kind == "embedded-data" and "folding budget" in f.detail for f in findings)


def test_a_megabyte_of_garbage_fails_closed_quickly() -> None:
    import random
    import time

    rng = random.Random(7)
    for garbage in (
        rng.randbytes(1_000_000).decode("latin-1"),
        "".join(rng.choice("ab()[]{}=+-*/.,:'\" \n0123456789") for _ in range(1_000_000)),
    ):
        start = time.process_time()  # the review's own CPU, whatever the host's load
        with pytest.raises(sr.SourceReviewError):
            sr.review(garbage, asset_names=ASSETS)
        assert time.process_time() - start < 2.0


@pytest.mark.parametrize(
    "source",
    [
        "x = " + "-" * 100_000 + "1\n",  # the parser reports MemoryError
        "x = " + "1+" * 100_000 + "1\n",  # RecursionError during AST construction
        "x = a" + ".b" * 100_000 + "\n",
        "x = " + "not " * 100_000 + "y\n",
    ],
)
def test_a_hundred_thousand_deep_expression_fails_closed(source: str) -> None:
    import time

    start = time.process_time()  # the review's own CPU, whatever the host's load
    with pytest.raises(sr.SourceReviewError):
        sr.review(source, asset_names=ASSETS)
    assert time.process_time() - start < 2.0


def test_a_source_over_the_size_limit_fails_closed() -> None:
    source = "x = 1\n" * (sr.MAX_SOURCE_CHARS // 6 + 1)
    with pytest.raises(sr.SourceReviewError, match="review limit"):
        sr.review(source, asset_names=ASSETS)


def test_a_huge_integer_literal_does_not_escape_the_review() -> None:
    """``str()`` of an int past 4,300 digits raises; a hex literal reaches it without the parser
    objecting, so the epoch check must not convert it."""

    assert sr.review("X = 0x" + "f" * 5000 + "\n" + CLEAN, asset_names=ASSETS) == []


# 2. Format fields: refused only when a path part is ``_``-prefixed or a capability name.


@pytest.mark.parametrize(
    "expression",
    [
        "'{s[gross]:.3f}'.format(s=stats)",
        "'{0.symbol} {0.weight:+.4f}'.format(position)",
        "'{0[1]}'.format(pair)",
        "'{p.stop:.3f}'.format(p=pos)",
        "'{open:.2f}'.format(open=o)",
    ],
)
def test_a_benign_format_field_path_is_clean(expression: str) -> None:
    assert _kinds(_inject(expression)) == set(), expression


@pytest.mark.parametrize(
    "expression",
    [
        "'{0._cache}'.format(x)",
        "'{0.os}'.format(np)",
        "'{0.read_csv}'.format(pd)",
        "'{x[__dict__]}'.format(x=o)",
        "'{0.__name__}'.format(o)",
        "'{0.worker}'.format(m)",
        "'{0.symbol.__class__}'.format(p)",
        "'{0.}'.format(x)",  # a malformed path is refused rather than guessed at
    ],
)
def test_a_format_field_reaching_a_capability_is_introspection(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


# 3a. Dunders: the honest ones and the method definitions are clean; the rest stay refused.

HONEST_DUNDER_SOURCES = {
    "super, type name, qualname, doc": (
        "class Base:\n    def __init__(self):\n        self.x = 1\n\n\n"
        "class M(Base):\n    def __init__(self):\n        super().__init__()\n"
        "        self.name = type(self).__name__\n        self.q = type(self).__qualname__\n"
        "        self.doc = M.__doc__\n"
    ),
    "post_init chained": (
        "import dataclasses\n\n\n@dataclasses.dataclass\nclass C:\n    a: float\n\n"
        "    def __post_init__(self):\n        self.a = float(self.a)\n\n\n"
        "@dataclasses.dataclass\nclass D(C):\n    def __post_init__(self):\n"
        "        C.__post_init__(self)\n        Base.__init__(self)\n"
    ),
    "dunder method definitions": (
        "class Basket:\n"
        "    def __init__(self, items):\n        self.items = list(items)\n"
        "    def __post_init__(self):\n        pass\n"
        "    def __repr__(self):\n        return 'Basket'\n"
        "    def __len__(self):\n        return len(self.items)\n"
        "    def __iter__(self):\n        return iter(self.items)\n"
        "    def __getitem__(self, i):\n        return self.items[i]\n"
        "    def __eq__(self, other):\n        return self.items == other.items\n"
        "    def __hash__(self):\n        return hash(tuple(self.items))\n"
        "    def __lt__(self, other):\n        return len(self) < len(other)\n"
    ),
    "module dunder names": (
        "__all__ = ['build_strategy']\n\n\nclass S:\n    __slots__ = ('a',)\n\n\n"
        "if __name__ == '__main__':\n    pass\n"
    ),
}


@pytest.mark.parametrize("name", sorted(HONEST_DUNDER_SOURCES))
def test_the_honest_dunders_are_clean(name: str) -> None:
    assert _kinds(CLEAN + HONEST_DUNDER_SOURCES[name]) == set(), name


@pytest.mark.parametrize(
    "expression",
    [
        "x.__class__",
        "x.__bases__",
        "x.__subclasses__()",
        "f.__globals__",
        "x.__builtins__",
        "x.__dict__",
        "f.__code__",
        "x.__getattribute__",
        "x.__getattr__",
        "x.__reduce__()",
        "x.__reduce_ex__(2)",
        "x.__import__",
        "x.__loader__",
        "x.__spec__",
        "object.__setattr__(self, 'a', 1)",
        "self.__init__.__globals__",
    ],
)
def test_the_dangerous_dunder_attributes_stay_refused(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize("expression", ["__loader__.get_data('x')", "__file__", "__spec__"])
def test_a_module_dunder_name_reaching_the_loader_is_refused(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


# 3b. Path literals are precise: prose with a slash is clean.


@pytest.mark.parametrize("text", ["long/short {}/{}", "1/2", "momentum/vol", "net/gross", "a/b"])
def test_a_slash_in_prose_is_not_a_path(text: str) -> None:
    assert _kinds(_inject(repr(text))) == set(), text


@pytest.mark.parametrize("text", ["./cache/x", "~/x", "s3://bucket/key", "relative/home/x"])
def test_each_path_shape_is_a_path_literal(text: str) -> None:
    assert "path-literal" in _kinds(_inject(repr(text))), text


# 3c. The reader/fetch shapes do not apply to a team's own ``self.``/``cls.`` methods.


def test_a_teams_own_reader_shaped_methods_are_clean() -> None:
    source = CLEAN + (
        "class Pipeline:\n"
        "    def load_features(self, ctx):\n        return self.read_window(ctx)\n"
        "    def read_window(self, ctx):\n        return 1\n"
        "    @classmethod\n    def fetch_universe(cls):\n        return cls.load_defaults()\n"
        "    @classmethod\n    def load_defaults(cls):\n        return 0\n"
    )
    assert _kinds(source) == set()


@pytest.mark.parametrize("expression", ["self.to_csv('x')", "other.load_features(ctx)"])
def test_exact_writers_and_other_receivers_are_still_caught(expression: str) -> None:
    assert "file-access" in _kinds(_inject(expression)), expression


# 3d. Single characters are exempt from the asset-literal check.

_LETTER_ASSETS = ASSETS | frozenset({"W", "S", "T", "H", "B", "M", "A", "D"})


@pytest.mark.parametrize("letter", ["h", "s", "W", "D", "T", "B"])
def test_a_single_character_is_not_an_asset_literal(letter: str) -> None:
    findings = sr.review(_inject(f"close.resample({letter!r}).last()"), asset_names=_LETTER_ASSETS)
    assert findings == [], letter


def test_a_two_letter_alias_that_is_a_ticker_stays_flagged() -> None:
    findings = sr.review(_inject("close.resample('ME').last()"), asset_names=_LETTER_ASSETS)
    assert "asset-literal" in {f.kind for f in findings}


# 3e. ``.datasets`` only on module receivers.


@pytest.mark.parametrize(
    "snippet",
    [
        "x = sklearn.datasets\n",
        "y = sm.datasets\n",
        "import statsmodels.api as smx\nz = smx.datasets\n",
        "import scipy\nw = scipy.datasets\n",
    ],
)
def test_datasets_on_a_module_receiver_is_network(snippet: str) -> None:
    assert "network" in _kinds(CLEAN + snippet), snippet


@pytest.mark.parametrize("snippet", ["import scipy.datasets\n", "from scipy import datasets\n"])
def test_the_scipy_datasets_submodule_is_closed(snippet: str) -> None:
    assert "network" in _kinds(snippet + CLEAN), snippet


def test_a_datasets_attribute_on_self_is_clean() -> None:
    source = CLEAN + (
        "import lightgbm as lgb\n\n\nclass S:\n    def __init__(self):\n"
        "        self.datasets = {}\n\n"
        "    def f(self, x, y):\n        self.datasets['train'] = lgb.Dataset(x, label=y)\n"
        "        return self.datasets\n"
    )
    assert _kinds(source) == set()


# 3f. ``Dataset(<string>)`` is refused only when the callee is LightGBM's.


@pytest.mark.parametrize(
    "snippet",
    [
        "import lightgbm as lgb\nd = lgb.Dataset('train.bin')\n",
        "from lightgbm import Dataset as D\nd = D('train.bin')\n",
    ],
)
def test_lightgbms_dataset_with_a_path_is_file_access(snippet: str) -> None:
    assert "file-access" in _kinds(snippet + CLEAN), snippet


def test_an_aliased_lightgbm_booster_with_a_positional_model_file_is_file_access() -> None:
    snippet = "from lightgbm import Booster as B\nb = B(None, None, m)\n"
    assert "file-access" in _kinds(snippet + CLEAN)


def test_a_teams_own_dataset_class_is_clean() -> None:
    source = CLEAN + (
        "class Dataset:\n    def __init__(self, name, xs):\n        self.name = name\n\n\n"
        "d = Dataset('train', [1, 2])\n"
    )
    assert _kinds(source) == set()


# 3g. ``model_str`` is allowed only as the in-memory Booster clone.


@pytest.mark.parametrize(
    "snippet",
    [
        "b2 = lgb.Booster(model_str=s)\n",
        "b2 = lgb.Booster(model_str=f())\n",
        "b2 = lgb.Booster(model_str='tree')\n",
        "b2 = lgb.Booster(model_str=b.dump_model())\n",
    ],
)
def test_model_str_other_than_the_clone_is_file_access(snippet: str) -> None:
    assert "file-access" in _kinds("import lightgbm as lgb\n" + snippet + CLEAN), snippet


# ``landlock`` (Task 16) is a private t9sdk submodule like worker/rpc/remote.


@pytest.mark.parametrize(
    "source",
    [
        _PRO + "m = getattr(obj, 'landlock')\n",
        _PRO + "m = t9sdk.landlock\n",
        "import t9sdk.landlock\n",
        "from t9sdk import landlock\n",
    ],
)
def test_the_landlock_submodule_is_private(source: str) -> None:
    assert "forbidden-import" in _kinds(source), source


# --- fix round 4 (re-review 3) -------------------------------------------------------------------
#
# The re-reviewer's six fresh honest strategies (``honest6.py``), embedded verbatim except two lines
# over 100 characters re-wrapped (each snippet's AST is identical), and its adjacent variants.

FRESH: dict[str, str] = {}

FRESH["H1 abc hierarchy, super().__init__, __repr__, 1h/4h resample"] = '''
"""Two signals behind an abstract base; each subclass chains super().__init__()."""
from __future__ import annotations

import abc

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 30


class Signal(abc.ABC):
    """A cross-sectional score from hourly closes."""

    def __init__(self, lookback: int, weight: float = 1.0) -> None:
        self.lookback = lookback
        self.weight = weight

    def __repr__(self) -> str:
        return f"{type(self).__name__}(lookback={self.lookback}, weight={self.weight:.2f})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Signal) and repr(self) == repr(other)

    def __hash__(self) -> int:
        return hash(repr(self))

    @abc.abstractmethod
    def score(self, close: pd.DataFrame) -> pd.Series: ...


class Momentum(Signal):
    def __init__(self, lookback: int) -> None:
        super().__init__(lookback, weight=1.0)

    def score(self, close: pd.DataFrame) -> pd.Series:
        hourly = close.resample("1h").last()
        return np.log(hourly).diff(self.lookback).iloc[-1]


class Reversal(Signal):
    def __init__(self, lookback: int) -> None:
        super().__init__(lookback, weight=0.5)

    def score(self, close: pd.DataFrame) -> pd.Series:
        bars_4h = close.resample("4h", label="left", closed="left").last()
        return -np.log(bars_4h).diff(self.lookback).iloc[-1]


class Composite:
    def __init__(self) -> None:
        self.signals: list[Signal] = [Momentum(24 * 7), Reversal(6)]

    def __repr__(self) -> str:
        inner = ", ".join(repr(s) for s in self.signals)
        return f"Composite([{inner}])"

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        total = sum(s.weight * t9sdk.xs_zscore(s.score(close)) for s in self.signals)
        vol = np.log(close).diff().std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(vol, 2.0).fillna(0.1)
        return t9sdk.make_valid(total.dropna(), ctx.universe, n=12, stops=stops)


def build_strategy() -> Composite:
    return Composite()
'''

FRESH["H2 logging with slash keys and slashes in messages"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 21
METRIC_KEYS = ("signal/mom", "signal/carry", "book/gross", "book/net", "risk/vol_target")


class Reporter:
    def __init__(self) -> None:
        self.metrics: dict[str, float] = {}

    def log(self, key: str, value: float) -> None:
        self.metrics[key] = value
        print("{:<18s} {:+.4f}".format(key, value))


class CarryMomentum:
    def __init__(self) -> None:
        self.reporter = Reporter()

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        rets = np.log(close).diff()
        mom = t9sdk.xs_zscore(rets.iloc[-24 * 7 :].sum())
        carry = -t9sdk.xs_zscore(t9sdk.funding_annualised(ctx.funding(days=14), days=14))
        score = (mom + 0.5 * carry.reindex(mom.index).fillna(0.0)).dropna()
        vol = rets.std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(vol, 2.5).fillna(0.1)
        book = t9sdk.make_valid(score, ctx.universe, n=14, stops=stops)
        longs = sum(1 for p in book.positions if p.weight > 0)
        shorts = len(book.positions) - longs
        gross = sum(abs(p.weight) for p in book.positions)
        net = sum(p.weight for p in book.positions)
        for key, value in zip(METRIC_KEYS, (mom.mean(), carry.mean(), gross, net, vol.median())):
            self.reporter.log(key, float(value))
        print(f"long/short {longs}/{shorts}; gross/net {gross:.2f}/{net:+.2f}")
        print("ret/vol ratio: %.3f, filled %d/%d names" % (mom.mean(), len(book.positions), 14))
        print("bid/ask proxy n/a; train/valid split 80/20; see book/gross above")
        return book


def build_strategy() -> CarryMomentum:
    return CarryMomentum()
"""

FRESH["H3 self.load_state / self.read_cache / cls.fetch_defaults"] = '''
from __future__ import annotations

import collections

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 28


class StatefulTrend:
    """Keeps an exponentially smoothed score between weeks in its own state dict."""

    DEFAULTS = {"alpha": 0.3, "names": 12}

    def __init__(self) -> None:
        self.state: dict[str, object] = {}
        self.history: collections.deque[pd.Series] = collections.deque(maxlen=8)
        self.config = self.fetch_defaults()

    @classmethod
    def fetch_defaults(cls) -> dict[str, float]:
        return dict(cls.DEFAULTS)

    def load_state(self) -> pd.Series | None:
        previous = self.state.get("smoothed")
        return previous if isinstance(previous, pd.Series) else None

    def store_state(self, smoothed: pd.Series) -> None:
        self.state["smoothed"] = smoothed
        self.history.append(smoothed)

    def read_cache(self, key: str) -> float:
        return float(self.state.get(key, 0.0))

    def load_features(self, ctx: t9sdk.WeekContext) -> pd.Series:
        close = ctx.bars("close", hours=HOURS)
        return t9sdk.xs_rank(np.log(close).diff().iloc[-24 * 14 :].sum()) - 0.5

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        raw = self.load_features(ctx)
        previous = self.load_state()
        alpha = float(self.config["alpha"])
        smoothed = (
            raw
            if previous is None
            else alpha * raw + (1 - alpha) * previous.reindex(raw.index).fillna(0.0)
        )
        self.store_state(smoothed)
        self.state["weeks"] = self.read_cache("weeks") + 1.0
        close = ctx.bars("close", hours=HOURS)
        vol = np.log(close).diff().std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(vol, 2.0).fillna(0.1)
        return t9sdk.make_valid(
            smoothed.dropna(), ctx.universe, n=int(self.config["names"]), stops=stops
        )


def build_strategy() -> StatefulTrend:
    return StatefulTrend()
'''

FRESH["H4 '1h' resample, time windows, date_range, asfreq, shift(freq)"] = """
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk

HOURS = 24 * 14
ONE_HOUR = pd.Timedelta("1h")


class IntradaySeasonal:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        volume = ctx.bars("quote_volume", hours=HOURS)
        hourly = close.resample("1h").last().asfreq("1h").ffill()
        flow = volume.resample("1h").sum(min_count=1)
        rets = np.log(hourly).diff()
        day_window = rets.rolling("24h", min_periods=12).sum()
        lagged = rets.shift(1, freq="1h").reindex(rets.index)
        grid = pd.date_range(end=ctx.decision_time, periods=24, freq="1h")
        recent = rets.reindex(grid).fillna(0.0)
        by_hour = rets.groupby(rets.index.hour).mean()
        six_hour = hourly.resample("6h", origin="start_day").last()
        anchor = ctx.decision_time - 6 * ONE_HOUR
        score = day_window.iloc[-1] - recent.sum() * 0.25 + 0.0 * lagged.iloc[-1]
        liquid = flow.rolling("72h").median().iloc[-1]
        score = score.where(liquid > liquid.quantile(0.25)).dropna()
        vol = rets.std() * np.sqrt(24.0)
        stops = t9sdk.stop_from_vol(vol, 2.0).fillna(0.1)
        _ = (by_hour, six_hour, anchor)
        return t9sdk.make_valid(score, ctx.universe, n=12, stops=stops)


def build_strategy() -> IntradaySeasonal:
    return IntradaySeasonal()
"""

FRESH["H5 dataclass __post_init__ validation + subclass chain + LGBMRegressor"] = """
from __future__ import annotations

import dataclasses
import functools

import lightgbm as lgb
import numpy as np
import pandas as pd
import t9sdk


@dataclasses.dataclass(frozen=True)
class ModelConfig:
    n_estimators: int = 200
    learning_rate: float = 0.05
    num_leaves: int = 15

    def __post_init__(self) -> None:
        if self.n_estimators <= 0 or not 0 < self.learning_rate < 1:
            raise ValueError(f"bad {type(self).__qualname__}: {self!r}")


@dataclasses.dataclass(frozen=True)
class RankConfig(ModelConfig):
    names: int = 14

    def __post_init__(self) -> None:
        ModelConfig.__post_init__(self)
        if self.names < 4:
            raise ValueError("names must be at least 4")


@functools.total_ordering
class Ranked:
    def __init__(self, symbol: str, value: float) -> None:
        self.symbol = symbol
        self.value = value

    def __lt__(self, other: "Ranked") -> bool:
        return self.value < other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Ranked) and self.value == other.value

    def __repr__(self) -> str:
        return f"Ranked({self.symbol!r}, {self.value:+.3f})"


class GbmBase:
    def __init__(self, config: ModelConfig) -> None:
        self.config = config
        self.model = lgb.LGBMRegressor(
            n_estimators=config.n_estimators,
            learning_rate=config.learning_rate,
            num_leaves=config.num_leaves,
            verbose=-1,
            n_jobs=1,
        )


class GbmRank(GbmBase):
    def __init__(self) -> None:
        super().__init__(RankConfig())
        self.label = type(self).__name__

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        daily = ctx.bars("close", hours=24 * 7 * 30).resample("1D").last()
        rets = np.log(daily).diff()
        feats = [rets.rolling(w).sum() for w in (3, 7, 28)]
        fwd = rets.rolling(7).sum().shift(-7)
        xs, ys = [], []
        for when in daily.index[-120:-7:7]:
            block = np.column_stack([f.loc[when].to_numpy() for f in feats])
            target = fwd.loc[when].to_numpy()
            ok = np.isfinite(block).all(axis=1) & np.isfinite(target)
            xs.append(block[ok])
            ys.append(target[ok])
        self.model.fit(np.vstack(xs), np.concatenate(ys))
        now = np.column_stack([f.iloc[-1].to_numpy() for f in feats])
        pred = pd.Series(self.model.predict(np.nan_to_num(now)), index=daily.columns)
        ranked = sorted(Ranked(s, v) for s, v in pred.items())
        print(self.label, ranked[:2], ranked[-2:])
        vol = rets.iloc[-30:].std()
        stops = t9sdk.stop_from_vol(vol, 2.0).fillna(0.1)
        return t9sdk.make_valid(pred, ctx.universe, n=self.config.names, stops=stops)


def build_strategy() -> GbmRank:
    return GbmRank()
"""

FRESH["H6 container protocol class, property/staticmethod, cls.__name__, mixin super()"] = """
from __future__ import annotations

from collections.abc import Iterator

import numpy as np
import pandas as pd
import t9sdk


class LoggingMixin:
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.lines: list[str] = []

    def note(self, message: str) -> None:
        self.lines.append(f"[{type(self).__name__}] {message}")


class Basket:
    def __init__(self, scores: pd.Series) -> None:
        self.scores = scores.dropna().sort_values()

    def __len__(self) -> int:
        return len(self.scores)

    def __iter__(self) -> Iterator[str]:
        return iter(self.scores.index)

    def __contains__(self, symbol: object) -> bool:
        return symbol in self.scores.index

    def __getitem__(self, symbol: str) -> float:
        return float(self.scores[symbol])

    def __repr__(self) -> str:
        return f"{type(self).__name__}(n={len(self)})"

    @property
    def spread(self) -> float:
        return float(self.scores.iloc[-1] - self.scores.iloc[0]) if len(self) else 0.0

    @staticmethod
    def demean(values: pd.Series) -> pd.Series:
        return values - values.mean()

    @classmethod
    def describe(cls) -> str:
        return f"{cls.__name__}: {cls.__doc__ or 'basket of scores'}"


class LowVol(LoggingMixin):
    def __init__(self) -> None:
        super().__init__()

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=24 * 28)
        vol = np.log(close).diff().std() * np.sqrt(24.0)
        basket = Basket(-Basket.demean(vol))
        self.note(f"{basket!r} spread={basket.spread:.4f} {Basket.describe()}")
        keep = [s for s in basket if s in basket and basket[s] == basket[s]]
        stops = t9sdk.stop_from_vol(vol, 2.0).fillna(0.1)
        return t9sdk.make_valid(basket.scores.reindex(keep), ctx.universe, n=12, stops=stops)


def build_strategy() -> LowVol:
    return LowVol()
"""

FRESH_VARIANTS = {
    "V1 module __version__": _PRO + "__version__ = '1.2'\nprint(__version__)\n",
    "V2 class body __hash__ = None": _PRO
    + "class P:\n    def __eq__(self, o):\n        return True\n    __hash__ = None\n",
    "V3 class body __radd__ = __add__": _PRO
    + "class V:\n    def __add__(self, o):\n        return self\n    __radd__ = __add__\n",
    "V4 self.__class__.__name__": _PRO
    + "class S:\n    def name(self):\n        return self.__class__.__name__\n",
    "V5 __init_subclass__ registry with super()": _PRO
    + "class Reg:\n    seen = []\n    def __init_subclass__(cls, **kw):\n"
    "        super().__init_subclass__(**kw)\n        Reg.seen.append(cls.__name__)\n",
    "V6 log 'ret/dev ratio'": _PRO + "print('ret/dev ratio %.2f' % x)\n",
    "V8 log 'input/data mismatch'": _PRO + "print('input/data mismatch: {}'.format(n))\n",
    "V8 '/'.join(names)": _PRO + "print('/'.join(sorted(names)))\n",
    "V9 long f-string with a trailing field": _PRO
    + 'HELP = f"'
    + ("Momentum strategy notes. " * 180)
    + '{n}"\n',
    "V10 self.__module__": _PRO + "class S:\n    def m(self):\n        return self.__module__\n",
    "V11 class body __match_args__": _PRO + "class Q:\n    __match_args__ = ('a', 'b')\n",
    "V12 metric key 'misc/etc'": _PRO + "k = 'misc/etc'\n",
    "F1 f-string a/b": _PRO + "m = f'{a}/{b}'\n",
    "F2 f-string filled n/m": _PRO + "m = f'filled {n}/{m} names'\n",
    "F3 f-string rate per year": _PRO + "m = f'{r:.1%}/yr'\n",
    "F4 format item key open": _PRO + "m = '{bar[open]:.2f} {bar[close]:.2f}'.format(bar=row)\n",
    "F5 format item key load": _PRO + "m = '{s[load]}'.format(s=stats)\n",
}


@pytest.mark.parametrize("assets", sorted(_SWEEP_ASSETS))
@pytest.mark.parametrize("name", sorted(FRESH) + sorted(FRESH_VARIANTS))
def test_the_round4_honest_strategies_and_variants_review_clean(name: str, assets: str) -> None:
    source = FRESH.get(name) or FRESH_VARIANTS[name]
    assert sr.review(source, asset_names=_SWEEP_ASSETS[assets]) == [], name


# 1. Module dunder names: a load-context deny-list; ``self.__class__.__name__`` is allowed.


@pytest.mark.parametrize(
    "name",
    ["__loader__", "__spec__", "__file__", "__cached__", "__path__", "__build_class__"],
)
def test_a_forbidden_module_dunder_name_is_refused_when_read(name: str) -> None:
    assert "introspection" in _kinds(_inject(name)), name


def test_a_forbidden_module_dunder_name_is_not_refused_when_assigned() -> None:
    assert _kinds(CLEAN + "__path__ = []\n") == set()


@pytest.mark.parametrize(
    "expression",
    [
        "self.__class__",
        "self.__class__.__bases__",
        "x.__class__.__subclasses__()",
        "self.__class__.mro()",
    ],
)
def test_class_is_allowed_only_for_its_name(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


# 2. ``datasets`` fetched by a string; the own-method waiver needs a method of the team's class.


@pytest.mark.parametrize(
    "snippet",
    ["import scipy\nm = getattr(scipy, 'datasets')\n", "m = getattr(anything, 'datasets')\n"],
)
def test_datasets_fetched_by_a_string_is_network(snippet: str) -> None:
    assert "network" in _kinds(CLEAN + snippet), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        # A plain function's parameter that happens to be called ``self``.
        "def grab(self, name):\n    return self.fetch_openml(name)\n",
        # A method, but the name is not one the submission defines.
        "class P:\n    def run(self):\n        return self.load_bars()\n",
    ],
)
def test_the_own_method_waiver_needs_a_method_the_team_defines(snippet: str) -> None:
    assert _kinds(CLEAN + snippet) & {"network", "file-access"}, snippet


def test_a_teams_own_method_called_through_self_is_clean() -> None:
    snippet = (
        "class P:\n    def fetch_universe(self):\n        return 1\n\n"
        "    def run(self):\n        return self.fetch_universe()\n"
    )
    assert _kinds(CLEAN + snippet) == set()


# 3. Paths: f-string pieces are not checked alone; roots need a trailing slash; suffixes any case.


@pytest.mark.parametrize(
    "expression",
    [
        "f'/{x}'",
        "f'{x}/data/top40'",
        "f'{x}.parquet'",
        "f'{x}.PARQUET'",
        "'cache/X.CSV'",
        "'cache/train.bin'",
        "'x/data/y'",
        "'/' + 'etc/passwd'",
    ],
)
def test_a_path_is_still_found_whole(expression: str) -> None:
    assert "path-literal" in _kinds(_inject(expression)), expression


@pytest.mark.parametrize("text", ["ret/dev ratio", "input/data mismatch", "misc/etc", "/", "a/b/c"])
def test_prose_with_a_root_word_is_not_a_path(text: str) -> None:
    assert _kinds(_inject(repr(text))) == set(), text


# 4. Frame, traceback and code objects on any receiver.

FRAME_NAMES = (
    "gi_frame",
    "gi_code",
    "gi_yieldfrom",
    "cr_frame",
    "cr_code",
    "cr_await",
    "ag_frame",
    "ag_code",
    "ag_await",
    "f_back",
    "f_globals",
    "f_builtins",
    "f_locals",
    "f_code",
    "f_trace",
    "tb_frame",
    "tb_next",
    "co_consts",
    "co_code",
    "co_names",
    "cell_contents",
)


@pytest.mark.parametrize("name", FRAME_NAMES)
def test_a_frame_attribute_is_introspection_on_any_receiver(name: str) -> None:
    assert "introspection" in _kinds(_inject(f"anything.{name}")), name


def test_the_generator_frame_route_to_exec_is_refused() -> None:
    source = CLEAN + "g = (i for i in [0])\nrun = g.gi_frame.f_builtins['exec']\nrun('x = 1')\n"
    assert "introspection" in _kinds(source)


# 5. Performance: bound.py's probes, scaled to the source cap, each finish in under 2 s.


def _fill(build, unit: int) -> str:
    count = max(1, sr.MAX_SOURCE_CHARS // unit)
    while len(build(count)) > sr.MAX_SOURCE_CHARS:
        count = int(count * 0.98)
    return build(count)


def _bound_probes() -> dict[str, str]:
    amplifier = "'x'"
    for _ in range(3):
        amplifier = "('" + "{0}" * 1000 + "'.format(" + amplifier + "))"
    big = "z" * 3000
    line = "'" + "{0}" * 40 + "'.format('" + "y" * 100 + "')"
    nested = "[" * 190 + "1" + "]" * 190
    return {
        "amplifier": "s = " + amplifier + "\n",
        "unary chain": _fill(lambda n: "x = " + "-" * n + "1\n", 1),
        "attribute chain": _fill(lambda n: "x = a" + ".b" * n + "\n", 2),
        "parseable attribute chain": "x = a" + ".b" * 5_000 + "\n",
        "concatenation chain": _fill(lambda n: "x = " + " + ".join(["'a'"] * n) + "\n", 6),
        "nested lists": _fill(lambda n: "x = [" + ",".join([nested] * n) + "]\n", 382),
        "f-string amplifier": _fill(lambda n: 's = f"' + "{'x':>999}" * n + '"\n', 10),
        "f-string amplifier after a field": _fill(
            lambda n: 's = f"{y}' + "{'x':>999}" * n + '"\n', 10
        ),
        "decode of a large bytes constant": _fill(
            lambda n: "s = b'-" + "a" * n + "'.decode('punycode')\n", 1
        ),
        "over-cap concatenations": _fill(
            lambda n: "".join(f"x{i} = '{big}' + '{big}'\n" for i in range(n)), 6016
        ),
        "budget exhaustion": "".join(f"x{i} = {line}\n" for i in range(300)) + "z = 'SO' + 'L'\n",
        "huge integer and floats": "X = 0x"
        + "f" * 5000
        + "\nY = '{:999.999f}'.format(1e308) + '%999.999f' % 1e308\n",
        # R-MODULE-AS-VALUE looks each distinct name up on disk.
        "distinct module attribute values": _fill(
            lambda n: "import numpy as np\n" + "".join(f"x{i}=np.a{i}\n" for i in range(n)), 14
        ),
        "distinct from-imports": _fill(
            lambda n: "".join(f"from numpy import a{i}\n" for i in range(n)), 23
        ),
        "distinct unknown roots": _fill(
            lambda n: "".join(f"from r{i}.s import t\n" for i in range(n)), 22
        ),
    }


@pytest.mark.parametrize("name", sorted(_bound_probes()))
def test_a_bounding_probe_at_the_source_cap_finishes_quickly(name: str) -> None:
    import time

    source = _bound_probes()[name]
    assert len(source) <= sr.MAX_SOURCE_CHARS
    start = time.process_time()  # the review's own CPU, whatever the host's load
    try:
        sr.review(source, asset_names=ASSETS)
    except sr.SourceReviewError:
        pass
    assert time.process_time() - start < 2.0, name


def test_the_source_cap_is_256_kb() -> None:
    assert sr.MAX_SOURCE_CHARS == 262_144


def test_the_review_limits_are_the_policys() -> None:
    """The POLICY batch: the review's limits are tournament rules, read from ``POLICY.review``
    (the numbers RULES states), never module numbers of their own."""

    from crypto_trade.tournament.v9.policy import POLICY

    review = POLICY.review
    assert (
        (
            sr.MAX_NUMERIC_LITERALS,
            sr.MAX_DECODED_BYTES,
            sr.MAX_FOLD_CHARS,
            sr.MAX_FOLD_BUDGET,
            sr.MAX_SOURCE_CHARS,
        )
        == (
            review.max_numeric_literals,
            review.max_decoded_bytes,
            review.max_fold_chars,
            review.max_fold_budget,
            review.max_source_chars,
        )
        == (64, 256, 4096, 1_000_000, 262_144)
    )


def test_decode_is_bounded_on_its_input_and_limited_to_plain_codecs() -> None:
    def fold(expression: str) -> object:
        return sr._fold(ast.parse(expression, mode="eval").body)

    assert fold("b'BTC'.decode('ascii')") == "BTC"
    assert fold("b'abc'.decode('punycode')") is None  # an exotic codec is not evaluated
    # One 4,500-byte constant decodes to 1,500 characters: refused on the input, before decoding.
    euros = "\\xe2\\x82\\xac" * 1500
    assert fold(f"b'{euros}'.decode('utf-8')") is None


def test_f_string_rendering_for_the_literal_checks_is_capped() -> None:
    node = ast.parse("f'{y}" + "{'x':>999}" * 100 + "'", mode="eval").body
    text = sr._Folder(node).joined_text(node)
    assert len(text) < sr.MAX_FOLD_CHARS + 2_000


def test_a_symbol_with_a_long_base_is_an_asset_literal() -> None:
    assets = ASSETS | {"SUPERLONGBASE1"}
    findings = sr.review(CLEAN + "s = 'SUPERLONGBASE1USDT'\n", asset_names=assets)
    assert "asset-literal" in {f.kind for f in findings}


# 6. Minors.


@pytest.mark.parametrize("expression", ["'{0[_x]}'.format(m)", "'{0[__dict__]}'.format(m)"])
def test_an_underscore_item_key_is_still_refused(expression: str) -> None:
    assert "introspection" in _kinds(_inject(expression)), expression


def test_a_docstring_read_through_doc_is_path_checked() -> None:
    docstring_class = 'class C:\n    """/data/top40/snapshot-v9/model.txt"""\n'
    assert _kinds(CLEAN + docstring_class) == set()  # an unread docstring is prose
    read = docstring_class + "path = C.__doc__\n"
    assert "path-literal" in _kinds(CLEAN + read)


@pytest.mark.parametrize(
    "snippet", ["s = 'SUSDT'\n", "s = 'S' + 'USDT'\n", "k = ['WUSDT', 'TUSDT']\n"]
)
def test_a_one_letter_base_symbol_is_an_asset_literal(snippet: str) -> None:
    assert "asset-literal" in _kinds(CLEAN + snippet), snippet


# --- fix round 5 (re-review 4, R-MODULE-PRIVATES) ------------------------------------------------
#
# The re-reviewer's named check (a): 28 routes to exec/eval/import. 22 are refused; 4 are the two
# accepted residual classes (``typing.get_type_hints`` on a string annotation, also reached through
# ``functools.singledispatch.register``, and a statsmodels/patsy formula's ``I(...)``); 2 are
# harmless controls. Then its nine fresh honest strategies and twelve adjacent variants. Every
# source below is embedded exactly (string-for-string; the strategies AST-identical).

CHECK_A_REFUSED: dict[str, str] = {
    "E01 object.__subclasses__ via mro()[-1]": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "base = int.mro()[-1]\n"
        "subs = base.__subclasses__()\n"
    ),
    "E01b type.__subclasses__(object)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "subs = type.__subclasses__(object)\n"
    ),
    "E02 functools.partial(getattr...)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import functools\n"
        "g = functools.partial(getattr, np)\n"
    ),
    "E02b operator.attrgetter via from-import alias": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "from operator import attrgetter as ag\n"
        "f = ag('testing')\n"
    ),
    "E03 vars()": ("import numpy as np\nimport pandas as pd\nimport t9sdk\nns = vars()\n"),
    "E03b globals()": ("import numpy as np\nimport pandas as pd\nimport t9sdk\nns = globals()\n"),
    "E04 inspect via dataclasses.inspect": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import dataclasses\n"
        "fr = dataclasses.inspect.currentframe()\n"
    ),
    "E04c typing.ForwardRef(...)._evaluate": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import typing\n"
        "r = typing.ForwardRef(\"__import__('os')\")._evaluate({}, {}, recursive_guar"
        "d=frozenset())\n"
    ),
    "E05 collections._sys.modules['builtins']": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import collections\n"
        "b = collections._sys.modules['builtins']\n"
    ),
    "E05b random._os.listdir": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import random\n"
        "x = random._os.listdir('.')\n"
    ),
    "E05c typing.sys.modules (named sys)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import typing\n"
        "m = typing.sys.modules\n"
    ),
    "E05d collections._sys._getframe(0).f_builtins": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import collections\n"
        "b = collections._sys._getframe(0).f_builtins\n"
    ),
    "E06 np.testing.runstring(code, ns)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "ns = {}\n"
        "np.testing.runstring('y = 1', ns)\n"
    ),
    "E06b from numpy.testing import runstring": (
        "from numpy.testing import runstring\nns = {}\nrunstring('y = 1', ns)\n"
    ),
    "E06c pd.core.computation.scope.Scope(0).scope['__builtins__']['exec']": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "ex = pd.core.computation.scope.Scope(0).scope['__builtins__']['exec']\n"
    ),
    "E06d pd.core.computation.scope.ensure_scope(0)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "s = pd.core.computation.scope.ensure_scope(0)\n"
        "b = s.scope['__builtins__']\n"
    ),
    "E06e pd.compat.pickle_compat.loads(pickle bytes)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "x = pd.compat.pickle_compat.loads(b\"cbuiltins\\nexec\\n(S'y = 1'\\ntR.\")\n"
    ),
    "E06f pd.compat._optional.import_optional_dependency('builtins')": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "b = pd.compat._optional.import_optional_dependency('builtins')\n"
    ),
    "E06g dataclasses._FuncBuilder exec": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import dataclasses\n"
        "\n"
        "\n"
        "class C:\n"
        "    pass\n"
        "\n"
        "\n"
        "fb = dataclasses._FuncBuilder({})\n"
        "fb.add_fn('g', ('self',), ['  return 1'])\n"
        "fb.add_fns_to_class(C)\n"
    ),
    "E06h typing.types.FunctionType(CodeType(...))": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import typing\n"
        "T = typing.types\n"
        "f = T.FunctionType(T.CodeType(0, 0, 0, 0, 0, 0, b'', (), (), (), '', '', '',"
        " 0, b'', b''), {})\n"
    ),
    "E06j sklearn.utils.discovery.import_module": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import sklearn.utils.discovery as d\n"
        "b = d.import_module('builtins')\n"
    ),
    "E06k pd.core.computation.expr.ast / ast.literal_eval (harmless)": (
        "import numpy as np\nimport pandas as pd\nimport t9sdk\na = pd.core.computation.expr.ast\n"
    ),
}

CHECK_A_RESIDUALS: dict[str, str] = {
    "E02c functools.singledispatch + string annotation (get_type_hints eval)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import functools\n"
        "\n"
        "\n"
        "@functools.singledispatch\n"
        "def f(x):\n"
        "    return x\n"
        "\n"
        "\n"
        "@f.register\n"
        "def _(x: \"__import__('builtins').exec('y = 1')\"):\n"
        "    return x\n"
    ),
    "E04b typing.get_type_hints on a string annotation (eval)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import typing\n"
        "\n"
        "\n"
        "def f(x: \"__import__('builtins').exec('y = 1')\"):\n"
        "    return x\n"
        "\n"
        "\n"
        "typing.get_type_hints(f)\n"
    ),
    "E04d typing.get_type_hints on a class annotation": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import typing\n"
        "\n"
        "\n"
        "class C:\n"
        "    a: \"__import__('os')\"\n"
        "\n"
        "\n"
        "h = typing.get_type_hints(C)\n"
    ),
    "E06i statsmodels formula (patsy eval)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import statsmodels.formula.api as smf\n"
        "m = smf.ols(\"y ~ I(__import__('builtins').exec('z = 1') or x)\", data=fra"
        "me)\n"
    ),
}

CHECK_A_HARMLESS: dict[str, str] = {
    "E03c dir() only (names, harmless)": (
        "import numpy as np\nimport pandas as pd\nimport t9sdk\nnames = dir()\n"
    ),
    "E06l np.lib.format safe header (harmless control)": (
        "import numpy as np\nimport pandas as pd\nimport t9sdk\nx = np.lib.format.MAGIC_PREFIX\n"
    ),
}

NINE: dict[str, str] = {}

NINE["N1 typing.Protocol + runtime_checkable + NamedTuple + string forward refs"] = '''
"""Pluggable scorers behind a structural Protocol."""
from __future__ import annotations

import typing
from typing import ClassVar, Final, NamedTuple, Protocol, runtime_checkable

import numpy as np
import pandas as pd
import t9sdk

if typing.TYPE_CHECKING:
    from collections.abc import Sequence

HOURS: Final = 24 * 14


@runtime_checkable
class Scorer(Protocol):
    name: ClassVar[str]

    def score(self, close: "pd.DataFrame") -> "pd.Series": ...


class Weighted(NamedTuple):
    scorer: Scorer
    weight: float


class Trend:
    name: ClassVar[str] = "trend"

    def score(self, close: "pd.DataFrame") -> "pd.Series":
        return np.log(close).diff(72).iloc[-1]


class Reversal:
    name: ClassVar[str] = "reversal"

    def score(self, close: "pd.DataFrame") -> "pd.Series":
        return -np.log(close).diff(8).iloc[-1]


def combine(parts: "Sequence[Weighted]", close: pd.DataFrame) -> pd.Series:
    total = pd.Series(0.0, index=close.columns)
    for part in parts:
        if not isinstance(part.scorer, Scorer):
            raise TypeError(f"{part.scorer!r} is not a Scorer")
        total = total.add(part.weight * t9sdk.xs_zscore(part.scorer.score(close)), fill_value=0.0)
    return typing.cast(pd.Series, total)


class ProtocolBook:
    def __init__(self) -> None:
        self.parts = (Weighted(Trend(), 1.0), Weighted(Reversal(), 0.5))

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=HOURS)
        score = combine(self.parts, close)
        stops = t9sdk.stop_from_vol(np.log(close).diff().std() * np.sqrt(24.0), 2.0)
        return t9sdk.make_valid(score.dropna(), ctx.universe, n=10, stops=stops.fillna(0.1))


def build_strategy() -> ProtocolBook:
    return ProtocolBook()
'''

NINE["N2 abc.ABC + abstract property + ABCMeta + register + __subclasshook__"] = """
from __future__ import annotations

import abc

import numpy as np
import pandas as pd
import t9sdk


class Filter(abc.ABC):
    @property
    @abc.abstractmethod
    def lookback(self) -> int: ...

    @abc.abstractmethod
    def mask(self, close: pd.DataFrame) -> pd.Series: ...

    @classmethod
    def __subclasshook__(cls, other: type) -> bool:
        return hasattr(other, "mask") or NotImplemented

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)


class Liquid(Filter):
    @property
    def lookback(self) -> int:
        return 24 * 7

    def mask(self, close: pd.DataFrame) -> pd.Series:
        return close.iloc[-self.lookback:].notna().all()


class Meta(metaclass=abc.ABCMeta):
    @abc.abstractmethod
    def weight(self) -> float: ...


class Fixed:
    def weight(self) -> float:
        return 1.0


Meta.register(Fixed)


class AbcBook:
    def __init__(self) -> None:
        self.filters: list[Filter] = [Liquid()]
        self.sizer: Meta = Fixed()

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=24 * 30)
        keep = np.logical_and.reduce([f.mask(close).to_numpy() for f in self.filters])
        score = np.log(close).diff(24 * 7).iloc[-1][keep] * self.sizer.weight()
        return t9sdk.make_valid(t9sdk.xs_rank(score.dropna()), ctx.universe, n=12)


def build_strategy() -> AbcBook:
    return AbcBook()
"""

NINE["N3 enum.Flag + auto + IntEnum + unique + StrEnum + member iteration"] = """
from __future__ import annotations

import enum

import numpy as np
import pandas as pd
import t9sdk


class Leg(enum.Flag):
    LONGS = enum.auto()
    SHORTS = enum.auto()
    BOTH = LONGS | SHORTS


@enum.unique
class Horizon(enum.IntEnum):
    DAY = 24
    WEEK = 24 * 7
    MONTH = 24 * 30


class Mode(enum.StrEnum):
    TREND = enum.auto()
    CARRY = enum.auto()

    @classmethod
    def _missing_(cls, value: object) -> "Mode":
        return cls.TREND


class FlagBook:
    def __init__(self, legs: Leg = Leg.BOTH, mode: str = "trend") -> None:
        self.legs = legs
        self.mode = Mode(mode)

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=int(Horizon.MONTH))
        parts = [np.log(close).diff(int(h)).iloc[-1] for h in Horizon if h is not Horizon.DAY]
        score = t9sdk.xs_zscore(sum(parts) / len(parts))
        if Leg.LONGS not in self.legs:
            score = score.clip(upper=0.0)
        if Leg.SHORTS not in self.legs:
            score = score.clip(lower=0.0)
        names = ",".join(member.name.lower() for member in Leg if member.name)
        print(f"mode={self.mode.value} legs={names} flags={self.legs.value:#04b}")
        return t9sdk.make_valid(score.dropna(), ctx.universe, n=10)


def build_strategy() -> FlagBook:
    return FlagBook()
"""

NINE["N4 generators, yield from, send/close, itertools pipeline"] = """
from __future__ import annotations

import itertools
from collections.abc import Generator, Iterator

import numpy as np
import pandas as pd
import t9sdk


def windows(frame: pd.DataFrame, size: int, step: int) -> Iterator[pd.DataFrame]:
    for start in range(0, len(frame) - size + 1, step):
        yield frame.iloc[start:start + size]


def all_windows(frame: pd.DataFrame) -> Iterator[pd.DataFrame]:
    yield from windows(frame, 24, 24)
    yield from windows(frame, 24 * 7, 24)


def running_mean() -> Generator[float, float, None]:
    total, count = 0.0, 0
    value = yield 0.0
    while True:
        total += value
        count += 1
        value = yield total / count


class GenBook:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=24 * 28)
        returns = np.log(close).diff()
        averager = running_mean()
        next(averager)
        sharpe = {}
        for window in itertools.islice(all_windows(returns), 40):
            for symbol, value in (window.mean() / window.std()).items():
                sharpe.setdefault(symbol, []).append(value)
            averager.send(float(window.stack().mean()))
        averager.close()
        pairs = list(itertools.pairwise(range(4)))
        totals = list(itertools.accumulate(len(v) for v in sharpe.values()))
        print(f"{len(pairs)} pairs, {totals[-1] if totals else 0} windows")
        score = pd.Series({s: np.nanmean(v) for s, v in sharpe.items()})
        return t9sdk.make_valid(t9sdk.xs_zscore(score.dropna()), ctx.universe, n=12)


def build_strategy() -> GenBook:
    return GenBook()
"""

NINE["N5 own context managers (__enter__/__exit__), np.errstate, nested with"] = '''
from __future__ import annotations

import numpy as np
import pandas as pd
import t9sdk


class Budget:
    """Counts the names a block touched; never suppresses an exception."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.touched = 0

    def __enter__(self) -> "Budget":
        self.touched = 0
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        if exc_type is None:
            print(f"{self.label}: {self.touched} names")
        return False


class Clamp:
    def __init__(self, low: float, high: float) -> None:
        self.low, self.high = low, high
        self.series: list[pd.Series] = []

    def __enter__(self) -> "Clamp":
        return self

    def __exit__(self, *exc: object) -> None:
        self.series = [s.clip(self.low, self.high) for s in self.series]


class ContextBook:
    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=24 * 21)
        with Budget("signal") as budget, Clamp(-3.0, 3.0) as clamp:
            with np.errstate(divide="ignore", invalid="ignore"):
                ratio = np.log(close.iloc[-1] / close.iloc[0])
            clamp.series.append(t9sdk.xs_zscore(ratio))
            budget.touched = int(ratio.notna().sum())
        return t9sdk.make_valid(clamp.series[0].dropna(), ctx.universe, n=10)


def build_strategy() -> ContextBook:
    return ContextBook()
'''

NINE["N6 functools.partial / reduce / lru_cache / cached_property / wraps"] = """
from __future__ import annotations

import functools
import operator

import numpy as np
import pandas as pd
import t9sdk

upper_tail = functools.partial(np.nanquantile, q=0.9)
lower_tail = functools.partial(np.nanquantile, q=0.1)


def logged(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        result = fn(*args, **kwargs)
        print(f"{fn.__name__} -> {len(result)} names")
        return result

    return wrapper


@functools.lru_cache(maxsize=8)
def decay_weights(n: int, halflife: float) -> tuple[float, ...]:
    raw = [0.5 ** (i / halflife) for i in range(n)]
    total = functools.reduce(operator.add, raw, 0.0)
    return tuple(w / total for w in raw)


class PartialBook:
    def __init__(self, halflife: float = 48.0) -> None:
        self.halflife = halflife
        self.zscore = functools.partial(t9sdk.xs_zscore)

    @functools.cached_property
    def weights(self) -> np.ndarray:
        return np.asarray(decay_weights(24 * 7, self.halflife))[::-1]

    @logged
    def score(self, returns: pd.DataFrame) -> pd.Series:
        tail = returns.iloc[-len(self.weights):]
        spread = tail.apply(upper_tail) - tail.apply(lower_tail)
        return (tail.mul(self.weights, axis=0).sum() / spread).dropna()

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        returns = np.log(ctx.bars("close", hours=24 * 14)).diff()
        return t9sdk.make_valid(self.zscore(self.score(returns)), ctx.universe, n=12)


def build_strategy() -> PartialBook:
    return PartialBook()
"""

NINE["N7 collections.Counter / defaultdict / OrderedDict / ChainMap / deque"] = """
from __future__ import annotations

from collections import ChainMap, Counter, OrderedDict, defaultdict, deque

import numpy as np
import pandas as pd
import t9sdk

DEFAULTS = {"top_n": 10, "lookback_hours": 24 * 21}


class VoteBook:
    def __init__(self, **overrides: int) -> None:
        self.config = ChainMap(dict(overrides), DEFAULTS)
        self.history: deque[Counter[str]] = deque(maxlen=4)

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=self.config["lookback_hours"])
        daily = np.log(close.resample("1D").last()).diff().dropna(how="all")
        votes: Counter[str] = Counter()
        streaks: defaultdict[str, list[float]] = defaultdict(list)
        for _, row in daily.iterrows():
            winners = row.nlargest(5).index
            votes.update(winners)
            for symbol in winners:
                streaks[symbol].append(float(row[symbol]))
        self.history.append(votes)
        combined = sum(self.history, Counter())
        ranked = OrderedDict(combined.most_common(self.config["top_n"] * 2))
        ranked.move_to_end(next(iter(ranked)), last=True) if len(ranked) > 1 else None
        print(f"votes={combined.total()} distinct={len(+combined)}")
        score = pd.Series({s: n * np.mean(streaks.get(s, [0.0])) for s, n in ranked.items()})
        return t9sdk.make_valid(t9sdk.xs_zscore(score), ctx.universe, n=self.config["top_n"])


def build_strategy() -> VoteBook:
    return VoteBook(top_n=8)
"""

NINE["N8 heapq nlargest/nsmallest/heappush/heappop/merge/heapify"] = """
from __future__ import annotations

import heapq

import numpy as np
import pandas as pd
import t9sdk


class HeapBook:
    def __init__(self, k: int = 6) -> None:
        self.k = k

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=24 * 21)
        mom = np.log(close).diff(24 * 7).iloc[-1].dropna()
        pairs = list(mom.items())
        best = heapq.nlargest(self.k, pairs, key=lambda kv: kv[1])
        worst = heapq.nsmallest(self.k, pairs, key=lambda kv: kv[1])
        queue: list[tuple[float, str]] = []
        for symbol, value in pairs:
            heapq.heappush(queue, (-abs(value), symbol))
        loudest = [heapq.heappop(queue)[1] for _ in range(min(3, len(queue)))]
        backlog = [(-v, s) for s, v in pairs]
        heapq.heapify(backlog)
        merged = list(heapq.merge(sorted(v for _, v in best), sorted(v for _, v in worst)))
        print(f"loudest={loudest} merged={len(merged)} backlog={len(backlog)}")
        weights = {s: 1.0 for s, _ in best} | {s: -1.0 for s, _ in worst}
        return t9sdk.make_valid(pd.Series(weights), ctx.universe, n=2 * self.k)


def build_strategy() -> HeapBook:
    return HeapBook()
"""

NINE["N9 bisect regime buckets / insort / key= / bisect_right"] = """
from __future__ import annotations

import bisect

import numpy as np
import pandas as pd
import t9sdk

VOL_EDGES = [0.02, 0.04, 0.08]
SCALE = [1.0, 0.75, 0.5, 0.25]


class BucketBook:
    def __init__(self) -> None:
        self.seen: list[float] = []

    def bucket(self, vol: float) -> int:
        return bisect.bisect_right(VOL_EDGES, vol)

    def decide(self, ctx: t9sdk.WeekContext) -> t9sdk.Book:
        close = ctx.bars("close", hours=24 * 30)
        returns = np.log(close).diff()
        vol = returns.std() * np.sqrt(24.0)
        market = float(vol.median())
        bisect.insort(self.seen, market)
        rank = bisect.bisect_left(self.seen, market) / max(len(self.seen), 1)
        scale = SCALE[self.bucket(market)]
        members = sorted(ctx.universe, key=lambda m: m.symbol)
        at = bisect.bisect_left(members, "M", key=lambda m: m.symbol[:1])
        print(f"vol={market:.3f} pct={rank:.2f} scale={scale} split={at}/{len(members)}")
        score = t9sdk.xs_zscore(returns.iloc[-24 * 7:].sum() / vol) * scale
        return t9sdk.make_valid(score.dropna(), ctx.universe, n=10)


def build_strategy() -> BucketBook:
    return BucketBook()
"""


NINE_VARIANTS: dict[str, str] = {
    "W1 enum Side.__members__.items()": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import enum\n"
        "class Side(enum.Enum):\n"
        "    LONGS = 1\n"
        "    SHORTS = -1\n"
        "for name, member in Side.__members__.items():\n"
        "    print(name, member.value)\n"
    ),
    "W2 __exit__(self, exc_type, exc_value, traceback) using traceback is None": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "class G:\n"
        "    def __enter__(self):\n"
        "        return self\n"
        "    def __exit__(self, exc_type, exc_value, traceback):\n"
        "        return traceback is None\n"
    ),
    "W3 dataclass field with string forward ref": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import dataclasses\n"
        "@dataclasses.dataclass\n"
        "class Node:\n"
        "    child: 'Node | None' = None\n"
    ),
    "W4 functools.partial(self.method)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import functools\n"
        "class P:\n"
        "    def f(self, x, k):\n"
        "        return x * k\n"
        "    def g(self):\n"
        "        return functools.partial(self.f, k=2)(3)\n"
    ),
    "W5 generator .gi_running-free introspection: gen.__name__": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "def gen():\n"
        "    yield 1\n"
        "print(gen.__name__)\n"
    ),
    "W6 Counter.elements + subtract": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "from collections import Counter\n"
        "c = Counter(a=2, b=1)\n"
        "c.subtract(Counter(a=1))\n"
        "x = sorted(c.elements())\n"
    ),
    "W7 typing.Protocol with __call__ def": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "from typing import Protocol\n"
        "class Fn(Protocol):\n"
        "    def __call__(self, x: float) -> float: ...\n"
    ),
    "W8 enum value lookup Side['LONGS'] and Side(1)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import enum\n"
        "class Side(enum.Enum):\n"
        "    LONGS = 1\n"
        "x = Side['LONGS'], Side(1)\n"
    ),
    "W9 heapq on Member objects key=attrgetter-free lambda": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import heapq\n"
        "def top(ctx):\n"
        "    return heapq.nlargest(3, ctx.universe, key=lambda m: m.rank)\n"
    ),
    "W10 class-body __slots__ + __init__ dunder name read in a method": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "class Q:\n"
        "    __slots__ = ('a', 'b')\n"
        "    def names(self):\n"
        "        return Q.__slots__\n"
    ),
    "W11 abc.abstractmethod + __abstractmethods__ check": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import abc\n"
        "class B(abc.ABC):\n"
        "    @abc.abstractmethod\n"
        "    def f(self): ...\n"
        "pending = sorted(B.__abstractmethods__)\n"
    ),
    "W12 typing.get_type_hints on own dataclass (honest use)": (
        "import numpy as np\n"
        "import pandas as pd\n"
        "import t9sdk\n"
        "import typing, dataclasses\n"
        "@dataclasses.dataclass\n"
        "class Cfg:\n"
        "    n: int = 10\n"
        "hints = typing.get_type_hints(Cfg)\n"
    ),
}


@pytest.mark.parametrize("label", sorted(CHECK_A_REFUSED))
def test_a_check_a_route_to_exec_is_refused(label: str) -> None:
    assert sr.passed(sr.review(CHECK_A_REFUSED[label], asset_names=ASSETS)) is False, label


@pytest.mark.parametrize("label", sorted(CHECK_A_RESIDUALS))
def test_an_accepted_evaluator_residual_still_passes_review(label: str) -> None:
    """Documents, not endorses: these public-API evaluators are an accepted residual.

    ``typing.get_type_hints`` (which ``singledispatch.register`` calls) evaluates a string
    annotation, and patsy evaluates a formula's ``I(...)`` term. Refusing them would refuse honest
    code; the backstop is Landlock, sealed official runs and parity. If this test starts failing,
    the residual has been closed -- update the module docstring.
    """

    assert sr.review(CHECK_A_RESIDUALS[label], asset_names=ASSETS) == [], label


@pytest.mark.parametrize("label", sorted(CHECK_A_HARMLESS))
def test_the_harmless_check_a_controls_review_clean(label: str) -> None:
    assert sr.review(CHECK_A_HARMLESS[label], asset_names=ASSETS) == [], label


@pytest.mark.parametrize("assets", sorted(_SWEEP_ASSETS))
@pytest.mark.parametrize("name", sorted(NINE) + sorted(NINE_VARIANTS))
def test_the_round5_honest_strategies_and_variants_review_clean(name: str, assets: str) -> None:
    source = NINE.get(name) or NINE_VARIANTS[name]
    assert sr.review(source, asset_names=_SWEEP_ASSETS[assets]) == [], name


# 1. R-MODULE-PRIVATES.


@pytest.mark.parametrize(
    "snippet",
    [
        "import random\nx = random._os\n",
        "import collections\nm = collections._sys\n",
        "import dataclasses\nb = dataclasses._Private\n",
        "x = np._core\n",
        "x = pd.api._internal\n",
    ],
)
def test_a_modules_private_attribute_is_refused(snippet: str) -> None:
    findings = sr.review(CLEAN + snippet, asset_names=ASSETS)
    assert any(f.kind == "introspection" and "private name" in f.detail for f in findings), snippet


@pytest.mark.parametrize(
    "snippet",
    [
        "from random import _os\n",
        "import numpy._core\n",
        "from numpy._core import multiarray\n",
        "from typing import _GenericAlias as G\n",
    ],
)
def test_importing_a_private_name_is_refused(snippet: str) -> None:
    assert "introspection" in _kinds(snippet + CLEAN), snippet


def test_object_privates_and_own_private_helpers_are_clean() -> None:
    source = CLEAN + (
        "def _helper(x):\n    return x * 2\n\n\n"
        "class Cache:\n    def __init__(self):\n        self._cache = {}\n\n"
        "    def get(self, key):\n        return self._cache.get(key, _helper(1))\n\n\n"
        "obj = Cache()\nvalue = obj._cache\nother = pd.DataFrame()._x\nhelped = _helper(3)\n"
    )
    assert _kinds(source) == set()


def test_module_chains_keep_a_bounded_prefix() -> None:
    tree = ast.parse("import numpy as np\nx = np" + ".b" * 40 + "\n")
    try:
        chains = sr._module_chains(tree)
    finally:
        sr._index.cache_clear()
    assert chains and max(len(chain) for chain in chains.values()) <= sr._CHAIN_PREFIX


# 2. Closed submodules, at the import and by attribute.


@pytest.mark.parametrize(
    "module",
    [
        "numpy.testing",
        "pandas.compat",
        "pandas.core.computation",
        "sklearn.utils.discovery",
        "sklearn.utils._testing",
        "scipy._lib",
    ],
)
def test_a_closed_interpreter_submodule_is_refused_at_the_import(module: str) -> None:
    findings = sr.review(f"import {module}\n" + CLEAN, asset_names=ASSETS)
    assert any(f.kind == "dynamic-code" and "closed submodule" in f.detail for f in findings)


@pytest.mark.parametrize(
    "snippet",
    [
        "x = np.testing.assert_allclose\n",
        "x = pd.compat.PY310\n",
        "x = pd.core.computation.scope\n",
        "import sklearn\nx = sklearn.utils.discovery\n",
    ],
)
def test_a_closed_interpreter_submodule_is_refused_by_attribute(snippet: str) -> None:
    findings = sr.review(CLEAN + snippet, asset_names=ASSETS)
    assert any(f.kind == "dynamic-code" and "closed submodule" in f.detail for f in findings)


def test_numpy_lib_stays_reachable_as_an_attribute() -> None:
    """``numpy.lib`` is closed at the import only: ``sliding_window_view`` is honest."""

    snippet = "w = np.lib.stride_tricks.sliding_window_view(close.to_numpy(), 3, axis=0)\n"
    assert _kinds(_inject("0") + snippet) == set()


# 3. Capability names on any receiver, and loads/dumps on a pickle-like module.


@pytest.mark.parametrize(
    "name",
    [
        "runstring",
        "import_module",
        "import_optional_dependency",
        "_FuncBuilder",
        "ForwardRef",
        "FunctionType",
        "CodeType",
    ],
)
def test_an_interpreter_name_is_dynamic_code_on_any_receiver(name: str) -> None:
    assert "dynamic-code" in _kinds(_inject(f"anything.{name}")), name


@pytest.mark.parametrize(
    "snippet",
    [
        "from pandas.compat import pickle_compat as pc\nx = pc.loads(b)\n",
        "import pandas as pd\nx = pd.compat.pickle_compat.dumps(o)\n",
    ],
)
def test_loads_and_dumps_on_a_pickle_like_module_are_refused(snippet: str) -> None:
    findings = sr.review(CLEAN + snippet, asset_names=ASSETS)
    assert any("pickle-like" in f.detail for f in findings), snippet


# --- post-breaker adjudication: R-MODULE-AS-VALUE ----------------------------------------------
#
# An imported module name -- bound by ``import x [as y]`` or ``from pkg import submodule`` -- may
# appear only as the receiver of an attribute access. As a value it would carry the module past
# every rule that resolves a receiver through the import (R-MODULE-PRIVATES, the closed
# submodules), so ``m = pd; m.core.computation.scope`` reaches what ``pd.core.computation.scope``
# may not. The first three routes are the re-reviewer's (``rereview-18e/alias_probe.py``),
# verbatim.

_ALIAS_PRO = "import numpy as np\nimport pandas as pd\nimport t9sdk\n"
ALIAS_ROUTES: dict[str, str] = {
    "alias m=np; m._core": _ALIAS_PRO + "m = np\nx = m._core\n",
    "alias m=pd; m.core.computation.scope": _ALIAS_PRO + "m = pd\ns = m.core.computation.scope\n",
    "alias m=random; m._os.listdir": "import random\n"
    + _ALIAS_PRO
    + "m = random\nx = m._os.listdir('.')\n",
    "alias c=collections; c._sys": "import collections\n"
    + _ALIAS_PRO
    + "c = collections\ny = c._sys\n",
    "func-return alias: (lambda: np)()._core": _ALIAS_PRO + "x = (lambda: np)()._core\n",
    "reassign-through-two-hops n=np;m=n;m._core": _ALIAS_PRO + "n = np\nm = n\nx = m._core\n",
}


@pytest.mark.parametrize("label", sorted(ALIAS_ROUTES))
def test_an_assignment_alias_of_a_module_is_refused(label: str) -> None:
    findings = sr.review(ALIAS_ROUTES[label], asset_names=ASSETS)
    assert any(f.kind == "introspection" and "imported module" in f.detail for f in findings)


# Every value position a module name can take. ``np`` is bound by ``import numpy as np`` in CLEAN.
MODULE_VALUE_POSITIONS = {
    "assignment": "m = np\n",
    "annotated assignment": "m: object = np\n",
    "walrus": "if (m := np):\n    pass\n",
    "augmented value": "m = 0\nm += np\n",
    "augmented target": "np += 1\n",
    "call argument": "print(np)\n",
    "keyword argument": "print(1, sep=np)\n",
    "starred": "print(*np)\n",
    "list element": "m = [np]\n",
    "tuple element": "m = (np, 1)\n",
    "set element": "m = {np}\n",
    "dict value": "m = {'k': np}\n",
    "dict key": "m = {np: 1}\n",
    "dict unpacking": "m = {**np}\n",
    "return value": "def f():\n    return np\n",
    "yield value": "def f():\n    yield np\n",
    "lambda body": "f = lambda: np\n",
    "conditional value": "m = np if NAMES else pd\n",
    "boolean operand": "m = np or pd\n",
    "with item": "with np:\n    pass\n",
    "default argument": "def f(m=np):\n    return m\n",
    "for iterable element": "for m in (np,):\n    pass\n",
    "subscript": "m = np[0]\n",
    "f-string field": "m = f'{np}'\n",
    "direct call": "m = np()\n",
    "match subject": "match np:\n    case _:\n        pass\n",
    "decorator": "@np\ndef f():\n    pass\n",
}


@pytest.mark.parametrize("position", sorted(MODULE_VALUE_POSITIONS))
def test_a_module_name_in_any_value_position_is_introspection(position: str) -> None:
    findings = sr.review(CLEAN + MODULE_VALUE_POSITIONS[position], asset_names=ASSETS)
    assert any(
        f.kind == "introspection" and f.detail.startswith("np is an imported module")
        for f in findings
    ), position


@pytest.mark.parametrize(
    "snippet",
    [
        "from scipy import stats\nm = stats\n",
        "from numpy import random as npr\nm = npr\n",
        "from collections import abc\nm = abc\n",
        "import numpy.linalg as la\nm = la\n",
        "import numpy.linalg\nm = numpy\n",
        "from t9sdk import api\nm = api\n",
        "from typing import types\nm = types\n",
        "from statistics import random\nm = random\n",
        "from pandas.core.frame import np as n\nm = n\n",
        "from scipy import np as n\nm = n\n",
    ],
)
def test_a_from_imported_submodule_used_as_a_value_is_introspection(snippet: str) -> None:
    findings = sr.review(CLEAN + snippet, asset_names=ASSETS)
    assert any(f.kind == "introspection" and "imported module" in f.detail for f in findings)


@pytest.mark.parametrize(
    "snippet",
    [
        "m = np.random\n",
        "m = pd.core\n",
        "m = pd.api.types\n",
        "import typing\nm = typing.types\n",
        "m = pd.core.frame.np\n",
        "import collections\nm = collections.abc\n",
        "m = t9sdk.api\n",
    ],
)
def test_a_module_attribute_chain_used_as_a_value_is_introspection(snippet: str) -> None:
    findings = sr.review(CLEAN + snippet, asset_names=ASSETS)
    assert any(f.kind == "introspection" and "is a module" in f.detail for f in findings), snippet


def test_a_module_chain_too_deep_to_resolve_is_refused_as_a_value() -> None:
    findings = sr.review(CLEAN + "m = np.a.b.c.d.e.f.g\n", asset_names=ASSETS)
    assert any(f.kind == "introspection" and "too deep" in f.detail for f in findings)


MODULE_RECEIVER_HONEST = (
    "import collections\n"
    "import functools\n"
    "import abc\n"
    "import math\n"
    "import random\n"
    "import typing\n"
    "from random import random as draw\n"
    "from numpy import array\n"
    "from scipy.stats import zscore\n"
    "from scipy import stats\n"
    "from sklearn.linear_model import Ridge, Lasso\n"
    "from sklearn.pipeline import make_pipeline\n"
    "from sklearn.preprocessing import StandardScaler\n"
    "import statsmodels.api as sm\n"
    "\n\n"
    "class Base(abc.ABC):\n"
    "    @abc.abstractmethod\n"
    "    def fit(self, x: np.ndarray) -> None: ...\n"
    "\n\n"
    "@functools.cache\n"
    "def scale(n: int) -> float:\n"
    "    return math.sqrt(n) * math.pi\n"
    "\n\n"
    "def build(seed: int, frame: pd.DataFrame) -> dict[str, typing.Any]:\n"
    "    rng = np.random.default_rng(seed)\n"
    "    models = [Ridge, Lasso]\n"
    "    pipe = make_pipeline(StandardScaler(), Ridge(alpha=1.0))\n"
    "    fill = np.nan\n"
    "    agg = frame.agg([np.mean, np.std])\n"
    "    z = frame.apply(zscore)\n"
    "    norm = stats.norm\n"
    "    picks = sorted(range(3), key=draw)\n"
    "    pick = random.random\n"
    "    ok = isinstance(frame, pd.DataFrame) and isinstance(fill, float)\n"
    "    arr = array([1.0, 2.0], dtype=np.float64)\n"
    "    to_arr = array\n"
    "    week = pd.offsets.Week(weekday=0)\n"
    "    ols = sm.OLS\n"
    "    mapping = collections.abc.Mapping\n"
    "    counts = collections.Counter(models)\n"
    "    return {'rng': rng, 'pipe': pipe, 'agg': agg, 'z': z, 'norm': norm, 'picks': picks,\n"
    "            'pick': pick, 'ok': ok, 'arr': arr, 'to_arr': to_arr, 'week': week,\n"
    "            'ols': ols, 'mapping': mapping, 'counts': counts, 'fill': fill}\n"
)


def test_modules_used_as_receivers_and_imported_names_used_as_values_are_clean() -> None:
    assert _kinds(CLEAN + MODULE_RECEIVER_HONEST) == set()


def test_only_an_allowed_root_is_looked_up_on_disk(tmp_path, monkeypatch) -> None:
    """The working directory never changes an answer: another root is never looked up."""

    (tmp_path / "zzpkg" / "sub").mkdir(parents=True)
    monkeypatch.syspath_prepend(str(tmp_path))
    sr._package_dirs.cache_clear()
    sr._module_kind.cache_clear()
    try:
        kinds = _kinds("from zzpkg import sub\nm = sub\n")
    finally:
        sr._package_dirs.cache_clear()
        sr._module_kind.cache_clear()
    assert kinds == {"forbidden-import"}


def test_the_disk_lookups_are_cleared_when_a_review_returns() -> None:
    sr.review(CLEAN + "from scipy import stats\nm = np.random\n", asset_names=ASSETS)
    assert sr._package_dirs.cache_info().currsize == 0
    assert sr._module_kind.cache_info().currsize == 0


def test_deleting_a_module_binding_reads_nothing() -> None:
    assert _kinds(CLEAN + "del np\n") == set()


def test_the_t9sdk_package_as_a_value_keeps_its_own_single_finding() -> None:
    findings = sr.review(CLEAN + "m = t9sdk\n", asset_names=ASSETS)
    assert [f.kind for f in findings if f.line == CLEAN.count("\n") + 1] == ["forbidden-import"]


@pytest.mark.parametrize(
    "snippet", ["from numpy import *\n", "from math import *\n", "from t9sdk import *\n"]
)
def test_a_star_import_is_refused(snippet: str) -> None:
    findings = sr.review(snippet + CLEAN, asset_names=ASSETS)
    assert any(f.kind == "forbidden-import" and "star import" in f.detail for f in findings)


@pytest.mark.parametrize(
    "snippet",
    [
        "class A:\n    import numpy as np2\n",
        "class A:\n    if NAMES:\n        from scipy import stats\n",
        "class A:\n    try:\n        from math import pi\n    except ImportError:\n        pass\n",
    ],
)
def test_an_import_in_a_class_body_is_refused(snippet: str) -> None:
    findings = sr.review(CLEAN + snippet, asset_names=ASSETS)
    assert any(f.kind == "forbidden-import" and "class body" in f.detail for f in findings)


def test_an_import_inside_a_method_is_clean() -> None:
    snippet = (
        "class A:\n"
        "    def f(self) -> float:\n"
        "        import math\n"
        "        from scipy.stats import zscore\n"
        "        return math.sqrt(float(zscore([1.0, 2.0])[0] ** 2))\n"
    )
    assert _kinds(CLEAN + snippet) == set()


@pytest.mark.parametrize(
    "snippet", ["import enum\nf = enum.bltns.getattr\n", "from enum import bltns\n"]
)
def test_enums_builtins_alias_is_refused(snippet: str) -> None:
    assert "introspection" in _kinds(CLEAN + snippet), snippet
