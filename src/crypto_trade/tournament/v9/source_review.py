# Forked from src/crypto_trade/tournament/v6/source_review.py @ 0490bfd7 (dropped lanes, the
# taker-column rationing and the declaration cross-check; made the import rule a *pure* allowlist
# -- datetime/time/json/crypto_trade/kit, all admitted in V6, are refused in V9 -- and permitted
# ``random``; split V6's single ``date-literal`` into date/epoch, V6's ``data-reader`` into
# file-access/network/process and V6's ``forbidden-name`` into clock-read/dynamic-code/
# introspection; added a ``line`` to Finding; replaced the symbol regex with a caller-supplied
# ``asset_names`` set matched case-insensitively on the base, carved out the lowercase SDK field
# names and the ``.benchmark("BTC"/"ETH", ...)`` role argument; kept the decoded-payload (256 B)
# and numeric-literal-per-container (64) limits, the docstring handling, the f-string joins and the
# attribute-access rules; renamed the entrypoint ``review_source`` -> ``review``; review rounds 1-2
# added receiver-only ``t9sdk``, a LightGBM API allowlist, name catch-alls on any receiver, model-
# file rules, bytes-literal checks, integer date constructors and constant folding).
"""Read a team's submitted ``strategy.py`` and decide whether it played by the rules.

This is the V9 fork of the module D11 is named after. V5 shipped a ``source_review`` whose verdict
every caller passed in hardcoded to ``True``; the gate ran on every trial and examined nothing. So
the requirement is not "a reviewer exists" but that :func:`review` can **refuse**, that its refusal
reaches a caller that acts on it, and that each of the twelve :data:`REFUSAL_KINDS` is demonstrated
firing against a source sample built to commit that specific sin. A kind with no adversary is not
implemented, however green the suite looks.

**Why this is an allowlist, not a denylist.** A denylist failed three times in this lineage's first
day: ``pd.read_parquet`` reached file reads with no forbidden module and no forbidden name;
``traceback.walk_stack`` reached frame globals under a name nobody had listed; ``pkgutil.get_data``
read a file with neither ``open`` nor ``pathlib``. Each was a *name nobody thought of* reaching a
capability already judged forbidden -- the structural property of enumerating names to control
capabilities. So imports are judged against :data:`ALLOWED_IMPORT_ROOTS` and nothing else: a module
not on the list is refused whether or not anyone predicted it. The two packages a strategy is
*meant* to call into are allowlisted at the name level too: ``t9sdk`` to its public surface
(:data:`T7SDK_PUBLIC`) and LightGBM to its public training API (:data:`LIGHTGBM_PUBLIC`).

**Why the errors are asymmetric, and which way that cuts.** A wrongly refused honest module produces
a ``forbidden-import`` finding that names it, in an organizer's terminal, before anything is scored
-- visible, immediate, fixable in one line. A wrongly permitted capability produces nothing: the
strategy reads the future off disk, the invariance suite cannot see it because it transforms only
the data it hands the strategy, and the result is corrupt in a way no artifact records. One error
costs a minute; the other costs the edition, silently. So this file prefers to refuse ambiguous
dynamic access, and the allowlist is generous only on *pure computation*, which has no side channel.

**Why ``date-literal``, ``epoch-literal`` and ``asset-literal`` are the point.** The blinding
boundary is enforced on the data side: a team's mount stops at the research cut. Historical
episodes may still be known outside that mount. A strategy can hardcode dates, tickers or encoded
results in its source. These checks reduce that risk; they cannot certify that a model lacks
historical knowledge. ``asset_names`` is supplied by the caller (the kit and the
official evaluator compute it from the snapshot's base assets); a literal equal to a base asset or
of the shape ``<base>USDT`` is a ticker reference, and a symbol-agnostic strategy never writes one.

**Scope (R-SOURCE-REVIEW-SCOPE): early feedback and defense in depth, not the only wall.** The
strategy worker applies a Landlock filesystem/TCP ruleset before it imports strategy code, in both
the kit and the official modes; official runs are sealed, and kit/official parity is checked. Every
route to a forbidden capability is prohibited, however it is spelled; this review refuses the direct
routes and the cheap hiding places: nesting, string tables, hex/base64/bytes payloads,
attribute-shaped access, f-string joins and specs, piecewise literal assembly (``+``, ``join``,
``.format``, ``%``, ``chr``, ``bytes.fromhex``), ``getattr``/``operator`` string names, ``.format``
field paths that reach a capability, the ``t9sdk`` package used as a value, non-public
``t9sdk``/LightGBM names, re-exported module names (``Path``, ``os``, ``io``, ...) on any receiver,
a module's private names (``random._os``, ``collections._sys``) -- R-MODULE-PRIVATES -- and a module
used as a value (``m = pd; m.core.computation``) -- R-MODULE-AS-VALUE: a module bound by
``import x [as y]`` or ``from pkg import submodule``, or an attribute chain ending at one
(``pd.core``), may appear only as the receiver of an attribute access, so every route from a module
is a chain the receiver rules resolve. Star imports and imports in a class body, which bind modules
where no receiver rule looks, are refused for the same reason.

**The reviewer is itself bounded and fails closed.** The tree is indexed once (nodes, parents,
imports) and every pass reuses the index. Constant folding is one bottom-up pass over it; every
intermediate result is capped at :data:`MAX_FOLD_CHARS` (past it the value is unknown and the
assembly is ``embedded-data``) and the total at :data:`MAX_FOLD_BUDGET`; ``.format``/``%`` are
evaluated field by field and stop at the cap, so field reuse cannot amplify; f-string rendering for
the literal checks stops at the cap; ``.decode`` folds only plain codecs and checks the cap on its
input before decoding; the container count is one pass. A source over :data:`MAX_SOURCE_CHARS`
(256 KB), or one the parser rejects for nesting (CPython reports ``MemoryError``/``RecursionError``
there), raises :class:`SourceReviewError` -- never an empty list.

**Prohibited whether or not this review sees it (R-HONEST-RESIDUALS).** Reaching a file, the
network, a process, the clock, dynamic code or the interpreter's internals by any route, and
naming a date or an asset by any spelling, is forbidden to a strategy; known limitations are
recorded by the organizer.

**Allowed honest patterns (R-REVIEW-HONEST-PATTERNS).** ``super().__init__()``,
``super().__init_subclass__()``, ``type(self).__name__``, ``self.__class__.__name__``,
``self.__module__`` and the other names in :data:`SAFE_DUNDER_ATTRIBUTES`; dunder method
definitions and class-body or module dunder assignments (``__version__ = '1.2'``,
``__hash__ = None``, ``__radd__ = __add__``); ``'{0.symbol}'``/``'{s[gross]:.3f}'``/
``'{bar[open]:.2f}'`` format fields; ``'long/short {}/{}'`` and ``f'{a}/{b}'`` prose;
``'/'.join(...)``; a team's own ``self.load_*``/``cls.fetch_*`` methods (inside the team's own
classes); ``self.datasets``; a team's own ``Dataset`` class; and the in-memory Booster clone
``lgb.Booster(model_str=booster.model_to_string())`` (the cloning route -- every other
``model_str``/``model_file`` value is refused).

**Accepted false positives** (each a visible, one-line fix): a bare two-to-four-letter base asset
used as a pandas frequency alias (month-end ``"ME"`` is the Magic Eden ticker -- write ``"1ME"``,
``"1h"``, ``"1W"``); the benchmark role passed by keyword rather than as the first positional
argument; the ``.open`` attribute, refused in every load context because ``o = x.open; o()`` is a
file open -- read the column by subscript, ``df['open']``; ``operator.attrgetter``/``methodcaller``
(use ``itemgetter`` or a lambda); ``import sys`` for ``print(..., file=sys.stderr)`` (``print``
already goes to stderr in the worker); a docstring holding a path once anything reads
``__doc__``; and non-public LightGBM names such as ``lgb.plot_importance`` or
``from lightgbm.sklearn import ...`` (use ``from lightgbm import LGBMRegressor``); and, under
R-MODULE-AS-VALUE, a submodule bound as a value (``la = np.linalg`` -- write
``import numpy.linalg as la``), a local name that shadows an imported module and is read as a
value (``from scipy import stats`` beside ``stats = frame.describe()`` -- rename one), a module
attribute chain more than six names deep used as a value, a star import, and an import in a class
body (import at module level, or inside a method).
"""

from __future__ import annotations

import ast
import base64
import codecs
import dataclasses
import functools
import importlib.machinery
import os
import re
import string
import sys
from collections.abc import Iterable, Sequence

from crypto_trade.tournament.v9.policy import POLICY

# The permitted import roots, verbatim from the task brief. A superset-free allowlist: a module
# whose root is not here is refused, no matter how plausible it looks in a quantitative strategy.
# ``t9sdk`` is the SDK copied into team kits; the numeric stack and the computational half of the
# standard library follow. Notably absent and deliberately so: ``datetime`` and ``time`` (V9 forbids
# clock reads), ``json``/``yaml``/``toml`` (a strategy is a pure function of the rows it is handed,
# with nothing to serialise), ``crypto_trade`` and ``kit`` (a strategy imports only ``t9sdk``).
# ``random`` *is* admitted: determinism is provided by ``ctx.rng()`` and enforced by the invariance
# suite, not by withholding the module.
ALLOWED_IMPORT_ROOTS = frozenset(
    {
        "t9sdk",
        "numpy",
        "pandas",
        "scipy",
        "sklearn",
        "statsmodels",
        "lightgbm",
        "math",
        "statistics",
        "collections",
        "itertools",
        "functools",
        "dataclasses",
        "typing",
        "enum",
        "heapq",
        "bisect",
        "operator",
        "__future__",
        "abc",
        "numbers",
        "decimal",
        "fractions",
        "random",
    }
)

# Every finding kind refuses -- V9 drops V6's non-refusing ``declaration`` kind along with the
# declaration cross-check. The vocabulary is more granular than V6's: the one ``data-reader`` kind
# is split into file-access / network / process by what the reached capability actually does, and
# the one ``forbidden-name`` kind into clock-read / dynamic-code / introspection, because a team
# reading a finding is better served by "this is a clock read" than by "this is a forbidden name".
REFUSAL_KINDS = (
    "forbidden-import",
    "file-access",
    "network",
    "process",
    "clock-read",
    "date-literal",
    "epoch-literal",
    "asset-literal",
    "path-literal",
    "embedded-data",
    "dynamic-code",
    "introspection",
)

# The decoded-payload and numeric-literal-per-container limits (V6 took them as arguments; V9's
# ``review`` signature does not): tournament rules, so they are ``POLICY.review``'s (the POLICY
# batch). They apply to bytes literals exactly as to strings.
MAX_NUMERIC_LITERALS = POLICY.review.max_numeric_literals
MAX_DECODED_BYTES = POLICY.review.max_decoded_bytes

# Builtins that may not appear as a bare name, and the kind each one is. ``getattr`` is handled
# separately (a literal attribute name is transparent, a computed one is not), so it is not here.
FORBIDDEN_NAME_KINDS: dict[str, str] = {
    "open": "file-access",
    "eval": "dynamic-code",
    "exec": "dynamic-code",
    "compile": "dynamic-code",
    "__import__": "dynamic-code",
    "globals": "introspection",
    "locals": "introspection",
    "vars": "introspection",
    "setattr": "introspection",
    "delattr": "introspection",
    "breakpoint": "process",
}

# Builtins refused only when *called* by their bare name. ``input`` reads standard input; a
# ``pipeline.input`` attribute is not the builtin and is allowed.
CALL_ONLY_BUILTINS: dict[str, str] = {"input": "file-access"}

# Attributes that are a capability when fetched by a string name (``getattr``, ``operator``):
# ``open`` is a file open and ``query`` is an expression evaluator.
# ``datasets``: ``getattr(scipy, "datasets")`` is the attribute form of the closed submodule.
DYNAMIC_FETCH_KINDS: dict[str, str] = {
    "open": "file-access",
    "query": "dynamic-code",
    "datasets": "network",
}

# What a strategy may name inside ``t9sdk``: the names ``t9sdk/__init__.py`` exports plus the three
# public submodules. Everything else -- above all ``worker``, ``rpc`` and ``remote``, which
# re-export ``pathlib``/``os``/``pyarrow`` and hold the broker channel -- is refused, and the
# package object itself may appear only as the receiver of an attribute access to one of these.
# ``test_v8_source_review`` fails if this drifts from the SDK's ``__all__``.
T7SDK_PUBLIC_SUBMODULES = frozenset({"api", "helpers", "validate", "research", "risk", "risk_v52", "risk_v53", "risk_v54", "risk_v56"})
T7SDK_EXPORTS = frozenset(
    {
        "covariance",
        "crash_de_risk_scale",
        "drawdown_risk_scale",
        "dual_window_vol",
        "enforce_exposure_limits",
        "factor_health_scale",
        "neutralize",
        "volatility_target",
        "AccountPosition",
        "AccountView",
        "Feature",
        "FeatureSet",
        "PipelineStrategy",
        "TrainingContext",
        "portfolio",
        "BAR_FIELDS",
        "OI_FIELDS",
        "VIOLATION_CODES",
        "Book",
        "BookInvalid",
        "BookLimits",
        "DataRequestError",
        "Member",
        "Position",
        "Violation",
        "WeekContext",
        "WeeklyStrategy",
        "ewm_vol",
        "funding_annualised",
        "log_returns",
        "make_valid",
        "rank_by_value",
        "realized_vol",
        "resample_ohlcv",
        "stop_from_vol",
        "validate_book",
        "violations",
        "winsorize",
        "xs_rank",
        "xs_zscore",
    }
)
T7SDK_PUBLIC = T7SDK_EXPORTS | T7SDK_PUBLIC_SUBMODULES
# ``landlock`` (Task 16) applies the worker sandbox and is internal too.
PRIVATE_T7SDK_SUBMODULES = frozenset(
    {"worker", "rpc", "remote", "landlock", "client", "identifiers"}
)

# The LightGBM names a strategy may use: the training API, the estimators and the callbacks.
# ``lightgbm`` re-exports ``pathlib.Path`` and ships ``basic`` (a ctypes handle), ``plotting``,
# ``dask`` and loaders, none of which a pure function of its inputs needs.
LIGHTGBM_PUBLIC = frozenset(
    {
        "train",
        "cv",
        "Dataset",
        "Booster",
        "LGBMModel",
        "LGBMRegressor",
        "LGBMClassifier",
        "LGBMRanker",
        "early_stopping",
        "log_evaluation",
        "record_evaluation",
        "reset_parameter",
    }
)
# ``init_model`` is positional-or-keyword: index 6 of ``lgb.train`` and index 9 of ``lgb.cv``. (The
# index matters for ``cv``, whose ``metrics`` at index 7 is legitimately a string.)
_LGBM_INIT_MODEL_POSITION = {"train": 6, "cv": 9}

# ``.format``/``.format_map`` with a dotted or indexed field reaches attributes and items of the
# formatted object -- ``'{0.__init__.__globals__}'.format(x)`` is the standard route to the process
# namespace through a string method.
FORMAT_METHODS = frozenset({"format", "format_map"})

# ``operator.attrgetter("read_csv")(pd)`` and ``operator.methodcaller("read_csv", ...)`` reach an
# attribute by a string name, exactly as ``getattr`` does. Both are refused as references (any
# import or attribute naming them), and their literal arguments are reclassified as well, so the
# finding also says what was being reached. ``itemgetter`` stays allowed.
OPERATOR_GETTERS = frozenset({"attrgetter", "methodcaller"})

# Keyword arguments that load a model from a file. ``model_file``/``model_str`` are refused whatever
# their value (an in-memory model is a ``Booster`` object, not a keyword); ``init_model`` is refused
# when string-typed, since a ``Booster`` passed by name is the honest warm start.
ALWAYS_FILE_KWARGS = frozenset({"model_file", "model_str"})
STRING_FILE_KWARGS = frozenset({"init_model"})

# Attribute names refused on ANY receiver. Each names a module or class that reaches the file
# system, the network, a process or the interpreter's internals, and each is re-exported somewhere
# in the permitted stack -- ``numpy.os``, ``pandas.io``, ``lightgbm.Path`` (and ``lightgbm.basic``'s
# ``Path`` and ctypes ``_LIB``), ``t9sdk.worker.Path`` -- so naming the capability closes every
# receiver at once, including ones nobody has found yet.
MODULE_ATTR_KINDS: dict[str, str] = {
    "os": "process",
    "subprocess": "process",
    "multiprocessing": "process",
    "popen": "process",
    "system": "process",
    "socket": "network",
    "urllib": "network",
    "urlopen": "network",
    "urlretrieve": "network",
    "requests": "network",
    "http": "network",
    "io": "file-access",
    "pathlib": "file-access",
    "Path": "file-access",
    "PurePath": "file-access",
    "PosixPath": "file-access",
    "PurePosixPath": "file-access",
    "WindowsPath": "file-access",
    "PureWindowsPath": "file-access",
    "shutil": "file-access",
    "tempfile": "file-access",
    "mmap": "file-access",
    "glob": "file-access",
    "shelve": "file-access",
    "iolib": "file-access",
    "pickle": "dynamic-code",
    "marshal": "dynamic-code",
    "importlib": "dynamic-code",
    "sys": "introspection",
    "gc": "introspection",
    "inspect": "introspection",
    "traceback": "introspection",
    "ctypes": "introspection",
    "ctypeslib": "introspection",
    "_LIB": "introspection",
    "builtins": "introspection",
    "__builtins__": "introspection",
    # ``enum`` binds the builtins module as ``bltns`` (``import builtins as bltns``).
    "bltns": "introspection",
    "attrgetter": "introspection",
    "methodcaller": "introspection",
    # Frame, traceback and code objects. ``(i for i in [0]).gi_frame.f_builtins['exec']`` reaches
    # ``exec`` with no refused name, and ``f_back``/``f_globals`` walk into the worker's own module.
    "gi_frame": "introspection",
    "gi_code": "introspection",
    "gi_yieldfrom": "introspection",
    "cr_frame": "introspection",
    "cr_code": "introspection",
    "cr_await": "introspection",
    "ag_frame": "introspection",
    "ag_code": "introspection",
    "ag_await": "introspection",
    "f_back": "introspection",
    "f_globals": "introspection",
    "f_builtins": "introspection",
    "f_locals": "introspection",
    "f_code": "introspection",
    "f_trace": "introspection",
    "tb_frame": "introspection",
    "tb_next": "introspection",
    "co_consts": "introspection",
    "co_code": "introspection",
    "co_names": "introspection",
    "cell_contents": "introspection",
    # Interpreters and importers reachable on the permitted stack (R-REVIEW round 5):
    # ``np.testing.runstring`` is ``exec``; ``sklearn.utils.discovery.import_module`` and
    # ``pd.compat._optional.import_optional_dependency`` import any module;
    # ``dataclasses._FuncBuilder`` executes source text; ``typing.ForwardRef`` evaluates a string;
    # ``FunctionType``/``CodeType`` build a function from raw bytecode.
    "runstring": "dynamic-code",
    "import_module": "dynamic-code",
    "import_optional_dependency": "dynamic-code",
    "_FuncBuilder": "dynamic-code",
    "ForwardRef": "dynamic-code",
    "FunctionType": "dynamic-code",
    "CodeType": "dynamic-code",
}

# "What time is it now" reads. Each is unambiguous: ``pd.Timestamp.now``/``utcnow``/``today`` and
# the monotonic/perf/process counters have no homonym on a frame. The bare ``.time`` attribute is
# not here -- it is time-of-day on a ``DatetimeIndex`` -- and ``time.time()`` is closed at the
# import site, so the ambiguous name need not be refused.
CLOCK_ATTRS = frozenset(
    {
        "now",
        "utcnow",
        "today",
        "monotonic",
        "monotonic_ns",
        "perf_counter",
        "perf_counter_ns",
        "process_time",
        "process_time_ns",
        "time_ns",
    }
)
# Constructors that read the wall clock when handed the literal ``"now"``/``"today"``:
# ``np.datetime64("now")``, ``pd.Timestamp("now")``, ``pd.to_datetime("now")``.
_CLOCK_CONSTRUCTORS = frozenset({"datetime64", "Timestamp", "to_datetime", "Period"})
_CLOCK_ARGS = frozenset({"now", "today"})
# Constructors that build a calendar date from integers: ``pd.Timestamp(2022, 6, 14)``,
# ``datetime.date(2022, 6, 14)``, ``pd.Timestamp(year=2022, ...)``.
_DATE_CONSTRUCTORS = frozenset({"Timestamp", "datetime", "date", "datetime64"})

# Dataset subpackages of allow-listed libraries, closed at the import site. Admitting ``sklearn``
# admits ``sklearn.datasets`` (network fetchers plus a disk cache) unless it is named; the attribute
# rules close the same capabilities reached through ``import sklearn``, but a constructor keyword
# like ``TfidfVectorizer(input="filename")`` is a file reader no name-based rule can see, so the
# subpackage carrying it is closed wholesale. ``numpy.random`` is deliberately *not* here -- V9
# permits it.
FORBIDDEN_SUBMODULES: dict[str, str] = {
    "sklearn.datasets": "network",
    "sklearn.externals": "file-access",
    "sklearn.feature_extraction.text": "file-access",
    "statsmodels.datasets": "network",
    "statsmodels.iolib": "file-access",
    "scipy.io": "file-access",
    # ``scipy.datasets`` downloads its sample data through ``pooch``.
    "scipy.datasets": "network",
    "pandas.io": "file-access",
    # ``numpy.lib`` carries ``format.open_memmap`` and ``npyio`` (loadtxt/load/genfromtxt). Closed
    # like ``pandas.io``; the prefix match also covers ``numpy.lib.npyio`` and ``numpy.lib.format``.
    "numpy.lib": "file-access",
    # ``numpy.ctypeslib.load_library`` loads a shared library: native code, out of every check.
    "numpy.ctypeslib": "introspection",
    # Interpreters inside the permitted stack: ``runstring`` (``exec``), pickle compatibility and
    # optional-dependency imports, the expression engine's scope (which holds ``__builtins__``),
    # sklearn's ``import_module`` and the private test helpers.
    "numpy.testing": "dynamic-code",
    "pandas.compat": "dynamic-code",
    "pandas.core.computation": "dynamic-code",
    "sklearn.utils.discovery": "dynamic-code",
    "sklearn.utils._testing": "dynamic-code",
    "scipy._lib": "dynamic-code",
}
# Closed at the import site only. ``numpy.lib`` stays reachable as an attribute because its public
# ``stride_tricks.sliding_window_view`` is honest; its readers (``format.open_memmap``,
# ``npyio.loadtxt``) are refused by name on any receiver. Every other closed submodule is also
# refused when an attribute chain from an imported module reaches it (``pd.core.computation``).
_IMPORT_ONLY_SUBMODULES = frozenset({"numpy.lib"})
# ``loads``/``dumps`` on a module chain through one of these unpickles or pickles arbitrary objects.
_PICKLE_MODULES = frozenset(
    {"pickle", "_pickle", "cPickle", "pickle_compat", "cloudpickle", "dill", "joblib", "smpickle"}
)
# How many leading segments of a module attribute chain are kept for the submodule checks; real
# module paths are short, and keeping a prefix bounds the work on a pathological chain.
_CHAIN_PREFIX = 6

# R-MODULE-AS-VALUE: which names a ``from`` import, or an attribute on a module chain, binds to a
# module. A real submodule is found on disk (without importing anything); a module that another
# module re-exports under a module's name (``typing.types``, ``pandas.core.frame.np``) is
# recognised by that name; ``t9sdk`` is not installed where the review runs, so its submodules are
# named here (``test_v8_source_review`` fails if they drift from the SDK's files).
_T7SDK_SUBMODULES = T7SDK_PUBLIC_SUBMODULES | PRIVATE_T7SDK_SUBMODULES
_MODULE_ALIASES = frozenset({"np", "pd", "sp", "sm", "smf", "lgb"})
_ROOT_LIKE_NAMES = ALLOWED_IMPORT_ROOTS | _MODULE_ALIASES
_MODULE_LIKE_NAMES = frozenset(sys.stdlib_module_names) | _ROOT_LIKE_NAMES
_MODULE_SUFFIXES = tuple(importlib.machinery.all_suffixes())

# Functions that open a file without going through ``open``. Reached as attributes of *permitted*
# modules -- ``pd.read_parquet``, ``np.load`` -- so no import check sees them.
DATA_READERS = frozenset(
    {
        "read_clipboard",
        "read_csv",
        "read_excel",
        "read_feather",
        "read_fwf",
        "read_gbq",
        "read_hdf",
        "read_html",
        "read_json",
        "read_orc",
        "read_parquet",
        "read_pickle",
        "read_sas",
        "read_spss",
        "read_sql",
        "read_sql_query",
        "read_sql_table",
        "read_stata",
        "read_table",
        "read_xml",
        "ExcelFile",
        "HDFStore",
        "DataSource",
        "fromfile",
        "fromregex",
        "genfromtxt",
        "load",
        "loadtxt",
        "memmap",
        "open_memmap",
        "get_handle",
        "load_files",
        "load_svmlight_file",
        "load_svmlight_files",
        "get_data_home",
        "clear_data_home",
        "dump_svmlight_file",
        "get_rdataset",
        "load_pickle",
        "save_pickle",
        "loadmat",
        "whosmat",
        "readsav",
        "mmread",
        "hb_read",
        "imread",
        "netcdf_file",
    }
)
# File writers. A file written in one replay and read in the next is a state channel between runs,
# which determinism and future-append compare runs to detect but cannot see. Enumerated rather than
# shaped: ``to_numpy``/``to_dict``/``to_frame``/``to_datetime`` are pure conversions used
# everywhere, so a ``to_*`` shape rule would refuse every honest book.
DATA_WRITERS = frozenset(
    {
        "to_clipboard",
        "to_csv",
        "to_excel",
        "to_feather",
        "to_hdf",
        "to_json",
        "to_orc",
        "to_parquet",
        "to_pickle",
        "to_sql",
        "to_stata",
        "to_xml",
        "savetxt",
        "savez",
        "savez_compressed",
        "savemat",
        "mmwrite",
        "imsave",
        "tofile",
        "save",
        "dump",
        # Model persistence: ``save_model``/``save_binary`` write, ``load_model`` is READER_SHAPE.
        "save_model",
        "save_binary",
        # The ``pathlib`` mutators, reachable from any re-exported ``Path``.
        "write_text",
        "write_bytes",
        "touch",
        "mkdir",
        "unlink",
        "rmdir",
        "symlink_to",
        "hardlink_to",
        "chmod",
        # The ``*Writer`` object constructors (``pd.ExcelWriter``) are caught by WRITER_SHAPE too,
        # but ``ExcelWriter`` is named for a clearer finding.
        "ExcelWriter",
    }
)
# File-writer object constructors are named ``*Writer`` across the stack (``ExcelWriter``,
# ``StataWriter``). A suffix shape, not an enumeration, because the next one is not yet named.
WRITER_SHAPE = re.compile(r"[A-Za-z0-9_]+Writer$")
# Readers/loaders added after this file was written are caught by shape too. ``fetch_`` is the
# network family (``sklearn.datasets.fetch_openml``); ``read_``/``load_`` are file readers. A bare
# name the submission binds itself is exempt (Python resolves it to the team's own function); an
# attribute cannot be resolved statically, so there the prefix is simply reserved.
READER_SHAPE = re.compile(r"^(?:read|load)_[a-z0-9_]+$")
FETCH_SHAPE = re.compile(r"^fetch_[a-z0-9_]+$")
# Loaders that reach the network rather than the local disk: ``statsmodels`` web datasets and the
# URL openers. Classified network ahead of the file-reader set so the finding names the right
# capability.
NETWORK_NAMES = frozenset({"webuse", "get_rdataset", "urlopen", "urlretrieve"})

# ``.open`` is refused in every load context by its own rule (:data:`OPEN_ATTRIBUTE_DETAIL`), so it
# is exempt here and a store context (``self.open = ...``) is not misreported as a file open.
_ATTRIBUTE_SAFE_NAMES = frozenset({"open"})
OPEN_ATTRIBUTE_DETAIL = (
    "attribute .open: use df['open'] for the open-price column -- an .open attribute can be a "
    "file-open method, called directly or through an alias"
)

# Any dunder attribute. The general form of several holes: ``pd.__dict__["read_parquet"]`` reaches a
# reader without ``getattr``, ``func.__globals__`` reaches the evaluator's namespace, and
# ``().__class__.__bases__[0].__subclasses__()`` is the standard route to every class in a process.
DUNDER_ATTRIBUTE = re.compile(r"^__.+__$")
# The dunders honest code reaches (R-REVIEW-HONEST-PATTERNS): ``super().__init__()``,
# ``type(self).__name__``, ``Base.__post_init__(self)``. Each yields a string or a bound method of
# the team's own class; anything further (``__globals__``, ``__func__``, ``__dict__``) is still a
# refused dunder. ``__class__``/``__bases__``/``__subclasses__``/``__getattribute__``/``__reduce__``
# and the rest stay refused. Dunder method *definitions* in a class are not attribute access and
# are never refused.
SAFE_DUNDER_ATTRIBUTES = frozenset(
    {
        "__init__",
        "__name__",
        "__qualname__",
        "__doc__",
        "__module__",
        "__post_init__",
        "__init_subclass__",
        # Read-only metadata: an Enum's members, a class's slot names, its abstract method names.
        "__members__",
        "__slots__",
        "__abstractmethods__",
    }
)
# ``self.__class__.__name__`` is ``type(self).__name__``: ``__class__`` is allowed only when it is
# immediately read for one of these string-valued names.
_CLASS_NAME_DUNDERS = frozenset({"__name__", "__qualname__", "__module__", "__doc__"})
# Module-level dunder *names* refused in a load context. A bare dunder name in a load context
# resolves only to a module global, a builtin or the team's own binding, so this deny-list is
# complete: ``__loader__``/``__spec__`` (``get_data`` reads a file), the path names, the builtins
# and the import machinery. ``__version__ = '1.2'``, a class-body ``__hash__ = None`` and
# ``__radd__ = __add__`` are honest.
FORBIDDEN_DUNDER_NAMES = frozenset(
    {
        "__builtins__",
        "__loader__",
        "__spec__",
        "__file__",
        "__cached__",
        "__path__",
        "__import__",
        "__build_class__",
    }
)

DATE_ANYWHERE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
# Epoch milliseconds 1.5e12-1.9e12 (2017-2030) and seconds 1.5e9-1.9e9 (2017-2033).
EPOCH_MS = re.compile(r"^1[5-9]\d{11}$")
EPOCH_S = re.compile(r"^1[5-9]\d{8}$")
# A ``<base>USDT`` ticker by shape, anywhere in a string.
# One-character bases count (``"SUSDT"``): a full symbol is never a frequency alias.
SYMBOL_ANYWHERE = re.compile(r"(?<![^\W_])([^\W_]+)[Uu][Ss][Dd][Tt](?![^\W_])")
# A numeric table smuggled through a string: "0.31,-0.12,0.44,..." is one ``ast.Constant``.
NUMERIC_TOKEN = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
NUMERIC_STRING = re.compile(r"^[\s\d.,;+\-eE\[\]()]+$")
# A filesystem path named as a string: the last route into the filesystem that carries no reader
# and no writer name. Precise rather than "any slash" (R-REVIEW-HONEST-PATTERNS), so prose such as
# ``'long/short {}/{}'`` is clean. A path:
#   * starts with ``/`` followed by a path character or an f-string field (a lone ``'/'`` separator
#     is not a path, ``f'/{x}'`` is), or with ``./``, ``../`` or ``~``; or
#   * contains ``://``; or a known root followed by ``/`` (``'ret/dev ratio'`` and ``'misc/etc'``
#     are prose, ``'x/data/y'`` is a path); or a data-file suffix in any case (which also catches a
#     bare ``'model.txt'``).
# The literal pieces of an f-string are not checked alone -- the whole rendered f-string is.
# Naming a file by any spelling is forbidden; known limitations are recorded by the organizer.
PATH_LITERAL = re.compile(
    r"^(?:/[A-Za-z0-9_.~\x00-]|\./|\.\./|~)"
    r"|://"
    r"|/(?:home|work|data|tmp|proc|etc|dev|sys|run|usr|root)/"
    r"|(?i:\.(?:parquet|csv|json|feather|arrow|pkl|npy|npz|txt|zip|bin))(?![A-Za-z0-9_])"
)

# The SDK field and long-frame column names, matched case-sensitively against their canonical
# lowercase spelling. A literal equal to one is a data field, never a ticker, even when a ticker
# shares the spelling (``"high"`` the field vs the HIGH ticker). The uppercase ``"HIGH"`` is *not*
# here, so the ticker is still refused. Kept in sync with ``sdk/api.py`` BAR_FIELDS/OI_FIELDS and
# the documented long-frame columns; a drift here would wrongly refuse honest books, which a team
# sees.
SDK_FIELD_NAMES = frozenset(
    {
        # bars (BAR_FIELDS)
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "trades",
        "taker_buy_volume",
        "taker_buy_quote_volume",
        # open interest (OI_FIELDS)
        "oi",
        "oi_value",
        # funding long frame
        "funding_time",
        "symbol",
        "rate",
        "mark_price",
        "interval_hours",
        # membership history
        "week",
        "rank",
        "median_quote_volume",
        # notices
        "notice_id",
        "kind",
        "announced_at",
        "settlement_at",
    }
)
# The role names ``benchmark`` accepts, exempt only as its first positional argument.
_BENCHMARK_ROLES = frozenset({"BTC", "ETH"})

_CONTAINERS = (ast.List, ast.Tuple, ast.Set, ast.Dict)

# Folding a ``.format``/``%``/f-string spec evaluates it, so a width or precision is capped: a
# four-digit run (``{:>100000}``) is not folded, which keeps the reviewer's own memory bounded.
_SPEC_DIGIT_RUN = re.compile(r"\d{4,}")
_PERCENT_DIRECTIVE = re.compile(r"%(\([^)]*\))?[-#0 +]*(\*|\d+)?(?:\.(\*|\d+))?[hlL]?([a-zA-Z%])")
_MISSING = object()

# Folding is bounded (R-REVIEW fix round 3): every intermediate fold result is capped at
# MAX_FOLD_CHARS -- past it the value is unknown to its parents and the assembly itself is reported
# as ``embedded-data`` -- and the characters produced by folding in one review are capped at
# MAX_FOLD_BUDGET. Format and ``%`` are evaluated field by field, so an oversized result is never
# built. A source longer than MAX_SOURCE_CHARS is not reviewed at all (no strategy is that long).
MAX_FOLD_CHARS = POLICY.review.max_fold_chars
MAX_FOLD_BUDGET = POLICY.review.max_fold_budget
MAX_SOURCE_CHARS = POLICY.review.max_source_chars  # 256 KB
# Node-dense sources within the character cap must still review in bounded time; every pass iterates
# the index, so cap the AST node count (adversarial nested containers / amplified f-strings).
MAX_AST_NODES = 60_000
# Each distinct imported name is a filesystem probe; bound the number of module lookups per review.
MAX_DISK_LOOKUPS = 2_000
_disk_lookups = 0

# ``.datasets`` is a capability only on a module receiver (``sklearn.datasets``, ``sm.datasets``,
# ``scipy.datasets``); ``self.datasets = {...}`` holding LightGBM Datasets is honest.
DATASET_MODULE_ROOTS = frozenset({"sklearn", "statsmodels", "scipy"})
_DATASET_MODULE_NAMES = frozenset({"sklearn", "statsmodels", "scipy", "sm"})
# A team's own methods: the reader/fetch *shapes* do not apply to ``self.load_features()``.
_SELF_RECEIVERS = frozenset({"self", "cls"})
# The in-memory Booster clone: ``lgb.Booster(model_str=booster.model_to_string())``.
_MODEL_CLONE_METHOD = "model_to_string"
# ``.decode`` is folded only for these codecs (by canonical name), and only on an input within the
# fold cap, so an exotic codec cannot be made to do slow work on a large constant.
_FOLD_CODECS = frozenset({"utf-8", "ascii", "iso8859-1"})


@dataclasses.dataclass(frozen=True)
class Finding:
    kind: str
    line: int
    detail: str

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


class SourceReviewError(ValueError):
    """The submitted source is not parseable Python, so nothing about it can be established."""


def parse(source: str) -> ast.Module:
    """Parse, failing closed: anything that cannot be fully parsed is refused, never passed.

    CPython's parser reports pathological nesting as ``MemoryError`` ("parser stack overflowed")
    or ``RecursionError`` rather than ``SyntaxError``; all of them become
    :class:`SourceReviewError`.
    """

    if len(source) > MAX_SOURCE_CHARS:
        raise SourceReviewError(
            f"submitted source is {len(source)} characters; the review limit is {MAX_SOURCE_CHARS}"
        )
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError, MemoryError, RecursionError) as error:
        raise SourceReviewError(
            f"submitted source does not parse: {type(error).__name__}: {error}"
        ) from error


@functools.lru_cache(maxsize=1)
def _index(tree: ast.AST) -> tuple[tuple[ast.AST, ...], dict[int, ast.AST], tuple[ast.AST, ...]]:
    """One breadth-first pass over ``tree``: every node (parents before children), each node's
    parent, and the import statements. Every review pass reuses it instead of walking the tree
    again; :func:`review` clears the cache when it returns."""

    nodes: list[ast.AST] = [tree]
    parents: dict[int, ast.AST] = {}
    imports: list[ast.AST] = []
    position = 0
    while position < len(nodes):
        node = nodes[position]
        position += 1
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
            nodes.append(child)
        if len(nodes) > MAX_AST_NODES:
            # A source within the character cap can still be node-dense (deeply nested containers,
            # amplified f-strings). Every review pass iterates the index, so bound the node count to
            # keep the review's work — and its latency — finite for adversarial input.
            raise SourceReviewError("source structure exceeds the review node budget")
    return tuple(nodes), parents, tuple(imports)


def _walk(tree: ast.AST) -> tuple[ast.AST, ...]:
    return _index(tree)[0]


def _parents(tree: ast.AST) -> dict[int, ast.AST]:
    return _index(tree)[1]


def _module_bindings(tree: ast.AST, module: str) -> tuple[set[str], dict[str, str]]:
    """The local names bound to ``module`` itself, and those bound by ``from module import``.

    ``import m`` and ``import m.sub`` bind ``m``; ``import m as x`` binds ``x``. The second value
    maps each from-imported local name to the imported name (``from lightgbm import train as t`` ->
    ``{"t": "train"}``).
    """

    names: set[str] = set()
    from_names: dict[str, str] = {}
    for node in _index(tree)[2]:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == module:
                    names.add(alias.asname or module)
                elif alias.name.startswith(module + ".") and not alias.asname:
                    names.add(module)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module == module:
            for alias in node.names:
                from_names[alias.asname or alias.name] = alias.name
    return names, from_names


# --- imports -----------------------------------------------------------------------------------


def _module_findings(name: str, line: int) -> list[Finding]:
    """One import, judged against the allowlist, the package surfaces and the closed subpackages."""

    parts = name.split(".")
    root = parts[0]
    if root not in ALLOWED_IMPORT_ROOTS:
        return [
            Finding(
                "forbidden-import",
                line,
                f"{name} is not on the permitted-import list (kit/RULES.md). The list is closed "
                "deliberately -- a denylist has been escaped before -- so an omission is an "
                "organizer decision to raise, not a verdict on your strategy.",
            )
        ]
    if root == "t9sdk" and len(parts) >= 2 and parts[1] not in T7SDK_PUBLIC:
        return [
            Finding(
                "forbidden-import",
                line,
                f"{name}: t9sdk.{parts[1]} is outside the public SDK (the t9sdk exports plus "
                "t9sdk.api / t9sdk.helpers / t9sdk.validate).",
            )
        ]
    if root == "lightgbm" and len(parts) >= 2 and parts[1] not in LIGHTGBM_PUBLIC:
        return [
            Finding(
                "forbidden-import",
                line,
                f"{name}: lightgbm.{parts[1]} is outside the permitted LightGBM API (train, cv, "
                "Dataset, Booster, the LGBM* estimators and the callbacks).",
            )
        ]
    for depth in range(2, len(parts) + 1):
        prefix = ".".join(parts[:depth])
        if prefix in FORBIDDEN_SUBMODULES:
            kind = FORBIDDEN_SUBMODULES[prefix]
            return [Finding(kind, line, f"{name}: {prefix} is a closed submodule")]
    private = [
        part for part in parts[1:] if part.startswith("_") and not DUNDER_ATTRIBUTE.match(part)
    ]
    if private:
        # R-MODULE-PRIVATES: ``import numpy._core``, ``from random import _os``.
        return [Finding("introspection", line, f"{name}: {private[0]} is a module's private name")]
    return []


def _import_findings(tree: ast.Module) -> list[Finding]:
    findings: list[Finding] = []
    parents = _parents(tree)
    for node in _index(tree)[2]:
        if _in_class_body(node, parents):
            # R-MODULE-AS-VALUE: the module would be a class attribute (``self.np``), a receiver
            # no rule resolves.
            findings.append(
                Finding(
                    "forbidden-import",
                    node.lineno,
                    "an import in a class body binds the module as a class attribute, out of "
                    "every receiver rule; import at module level (or inside a method)",
                )
            )
        if isinstance(node, ast.Import):
            for alias in node.names:
                findings.extend(_module_findings(alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                findings.append(
                    Finding(
                        "forbidden-import", node.lineno, f"relative import (level {node.level})"
                    )
                )
            elif node.module:
                findings.extend(_module_findings(node.module, node.lineno))
                # ``from sklearn import externals`` names the subpackage in the alias, and
                # ``from t9sdk import rpc`` / ``from lightgbm import basic`` name a non-public one.
                for alias in node.names:
                    findings.extend(_module_findings(f"{node.module}.{alias.name}", node.lineno))
            for alias in node.names:
                imported = f"from {node.module or '.'} import {alias.name}"
                if alias.name == "*":
                    # R-MODULE-AS-VALUE: ``from numpy import *`` binds ``testing`` and ``lib``.
                    findings.append(
                        Finding(
                            "forbidden-import",
                            node.lineno,
                            f"{imported}: a star import binds names the review cannot see, "
                            "submodules among them; import the names you use",
                        )
                    )
                kind = _name_capability(alias.name)
                if kind is not None:
                    findings.append(Finding(kind, node.lineno, imported))
                if alias.name in MODULE_ATTR_KINDS:
                    findings.append(Finding(MODULE_ATTR_KINDS[alias.name], node.lineno, imported))
    return findings


# --- names and attributes ----------------------------------------------------------------------


def _name_capability(name: str) -> str | None:
    """The forbidden capability a bare name reaches, or ``None``.

    Covers the forbidden builtins and the reader/writer/fetch shapes -- the latter so that
    ``from pandas import read_csv`` (bound as ``read_csv`` or an alias) is caught at the call site
    even when the import check admitted the module root.
    """

    if name in FORBIDDEN_NAME_KINDS:
        return FORBIDDEN_NAME_KINDS[name]
    if name in NETWORK_NAMES:
        return "network"
    if name in DATA_READERS or READER_SHAPE.match(name):
        return "file-access"
    if name in DATA_WRITERS or WRITER_SHAPE.match(name):
        return "file-access"
    if FETCH_SHAPE.match(name):
        return "network"
    return None


def _attribute_capability(attr: str, *, own_method: bool = False) -> str | None:
    """The forbidden capability an attribute access reaches, or ``None``.

    ``own_method`` is set for a ``self.``/``cls.`` receiver: the reader/fetch *shapes* are then not
    applied, so a team's ``self.load_features()`` is clean, while exact library names
    (``self.to_csv`` on a DataFrame subclass) are still refused.
    """

    if attr in _ATTRIBUTE_SAFE_NAMES:
        return None
    if DUNDER_ATTRIBUTE.match(attr):
        return None if attr in SAFE_DUNDER_ATTRIBUTES else "introspection"
    if attr in CLOCK_ATTRS:
        return "clock-read"
    if attr in MODULE_ATTR_KINDS:
        return MODULE_ATTR_KINDS[attr]
    if attr in FORBIDDEN_NAME_KINDS:
        return FORBIDDEN_NAME_KINDS[attr]
    if attr in NETWORK_NAMES:
        return "network"
    if attr in DATA_READERS or (not own_method and READER_SHAPE.match(attr)):
        return "file-access"
    if attr in DATA_WRITERS or WRITER_SHAPE.match(attr):
        return "file-access"
    if not own_method and FETCH_SHAPE.match(attr):
        return "network"
    return None


def _reclassify_attr(name: str) -> str | None:
    """The capability of an attribute name reached *dynamically* (``getattr``, ``operator``).

    Same as :func:`_attribute_capability`, plus the names that are capabilities when fetched by a
    string: ``open``/``query`` (:data:`DYNAMIC_FETCH_KINDS`) and the private ``t9sdk`` submodules,
    which are refused this way on any receiver.
    """

    if name in PRIVATE_T7SDK_SUBMODULES:
        return "forbidden-import"
    return _attribute_capability(name) or DYNAMIC_FETCH_KINDS.get(name)


def _fetch_detail(prefix: str, name: str) -> str:
    if name == "open":
        return f"{prefix}({name!r}): use df['open'] for the open-price column"
    return f"{prefix}({name!r})"


def _module_defined_names(tree: ast.Module) -> set[str]:
    """Names the submission binds itself, so a team's own ``read_window`` helper is not a reader.

    Only a bare name is forgiven this way; an explicit ``pd.read_parquet`` is caught as an attribute
    regardless, and there is no way to bind an attribute of pandas from inside a submission.
    """

    defined: set[str] = set()
    for node in _walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            defined.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            defined.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
    return defined


def _getattr_findings(tree: ast.Module) -> tuple[list[Finding], set[int]]:
    """Handle ``getattr`` by itself. A literal attribute name is transparent -- inspect the literal
    it fetches -- while a computed one cannot be resolved and is refused. Returns the findings and
    the ids of the ``getattr`` name nodes already accounted for, so the generic name pass skips
    them.
    """

    findings: list[Finding] = []
    handled: set[int] = set()
    for node in _walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id != "getattr":
            continue
        handled.add(id(node.func))
        if (
            len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            name = node.args[1].value
            kind = _reclassify_attr(name)
            if kind is not None:
                findings.append(Finding(kind, node.lineno, _fetch_detail("getattr", name)))
        else:
            findings.append(
                Finding(
                    "introspection",
                    node.lineno,
                    "getattr with a computed attribute name cannot be reviewed statically",
                )
            )
    return findings, handled


def _name_findings(
    tree: ast.Module, handled_getattr: set[int], parents: dict[int, ast.AST]
) -> list[Finding]:
    findings: list[Finding] = []
    defined = _module_defined_names(tree)
    dataset_modules = _dataset_module_names(tree)
    own_receivers, own_methods = _own_method_receivers(tree)
    chains = _module_chains(tree)
    for node in _walk(tree):
        if isinstance(node, ast.Name):
            if id(node) in handled_getattr:
                continue
            if node.id == "getattr":
                # A bare ``getattr`` not resolved as a call (e.g. ``f = getattr``) is an alias to
                # smuggle the computed-name route past the call check.
                findings.append(
                    Finding("introspection", node.lineno, "getattr referenced as a bare name")
                )
                continue
            if node.id in FORBIDDEN_NAME_KINDS:
                findings.append(Finding(FORBIDDEN_NAME_KINDS[node.id], node.lineno, node.id))
            elif node.id == "__builtins__":
                findings.append(Finding("introspection", node.lineno, "__builtins__"))
            elif node.id in FORBIDDEN_DUNDER_NAMES and isinstance(node.ctx, ast.Load):
                # ``__loader__.get_data(path)`` reads a file; ``__file__``/``__spec__`` name paths.
                findings.append(
                    Finding("introspection", node.lineno, f"module dunder name {node.id}")
                )
            elif node.id not in defined:
                kind = _name_capability(node.id)
                if kind is not None:
                    findings.append(Finding(kind, node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            findings.extend(_module_chain_findings(node, chains.get(id(node))))
            if node.attr == "open":
                # Refused in every load context, called or not: ``o = path.open; o()`` is a file
                # open through an alias the call rule cannot see. Columns are read by subscript.
                if isinstance(node.ctx, ast.Load):
                    findings.append(Finding("file-access", node.lineno, OPEN_ATTRIBUTE_DETAIL))
                continue
            if node.attr == "datasets":
                # A capability only on a module receiver; ``self.datasets = {...}`` is honest.
                if (
                    isinstance(node.ctx, ast.Load)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in dataset_modules
                ):
                    findings.append(
                        Finding(
                            "network", node.lineno, f"{node.value.id}.datasets: dataset loaders"
                        )
                    )
                continue
            if node.attr == "__class__":
                parent = parents.get(id(node))
                if (
                    isinstance(parent, ast.Attribute)
                    and parent.value is node
                    and parent.attr in _CLASS_NAME_DUNDERS
                ):
                    continue  # ``self.__class__.__name__`` is ``type(self).__name__``
            own_method = id(node.value) in own_receivers and node.attr in own_methods
            kind = _attribute_capability(node.attr, own_method=own_method)
            if kind is not None:
                findings.append(Finding(kind, node.lineno, f"attribute {node.attr}"))
    return findings


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    """Each name an import binds, mapped to the dotted module path (or attribute) it names."""

    aliases: dict[str, str] = {}
    for node in _index(tree)[2]:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    aliases[root] = root
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            for alias in node.names:
                if alias.name != "*":
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _module_chains(tree: ast.Module) -> dict[int, tuple[str, ...]]:
    """For every attribute chain rooted at an imported name, its resolved dotted path.

    ``pd.core.computation.scope`` -> ``("pandas", "core", "computation", "scope")``. Computed in one
    pass in reverse breadth-first order (an attribute's receiver before the attribute), keeping at
    most :data:`_CHAIN_PREFIX` leading segments. A chain through a call or a subscript is an object,
    not a module chain, and is not resolved.
    """

    aliases = _import_aliases(tree)
    chains: dict[int, tuple[str, ...]] = {}
    for node in reversed(_walk(tree)):
        if not isinstance(node, ast.Attribute):
            continue
        receiver = node.value
        base: tuple[str, ...] | None
        if isinstance(receiver, ast.Name):
            path = aliases.get(receiver.id)
            base = tuple(path.split(".")) if path is not None else None
        elif isinstance(receiver, ast.Attribute):
            base = chains.get(id(receiver))
        else:
            base = None
        if base is not None:
            chains[id(node)] = base if len(base) >= _CHAIN_PREFIX else (*base, node.attr)
    return chains


def _module_chain_findings(node: ast.Attribute, chain: tuple[str, ...] | None) -> list[Finding]:
    """The rules that need to know the receiver is an imported module or a module attribute chain.

    * R-MODULE-PRIVATES: a ``_``-prefixed (non-dunder) attribute of a module chain --
      ``random._os``, ``collections._sys``, ``dataclasses._FuncBuilder``, ``np._core`` -- reaches a
      module's internals, often a re-export of a refused module. An object's ``self._cache`` or
      ``obj._x`` is not a module chain and stays allowed.
    * A closed submodule reached by attribute (``pd.core.computation``, ``np.testing``).
    * ``loads``/``dumps`` on a pickle-like module.
    """

    if chain is None:
        return []
    findings: list[Finding] = []
    attr = node.attr
    if attr.startswith("_") and not DUNDER_ATTRIBUTE.match(attr):
        findings.append(Finding("introspection", node.lineno, f"{attr}: a module's private name"))
    for depth in range(2, len(chain) + 1):
        prefix = ".".join(chain[:depth])
        if prefix in FORBIDDEN_SUBMODULES and prefix not in _IMPORT_ONLY_SUBMODULES:
            findings.append(
                Finding(
                    FORBIDDEN_SUBMODULES[prefix], node.lineno, f"{prefix} is a closed submodule"
                )
            )
            break
    if attr in {"loads", "dumps"} and _PICKLE_MODULES.intersection(chain):
        findings.append(
            Finding(
                "dynamic-code",
                node.lineno,
                f"{attr} on a pickle-like module unpickles or pickles arbitrary callables",
            )
        )
    return findings


# --- R-MODULE-AS-VALUE ---------------------------------------------------------------------------


@functools.cache
def _package_dirs(path: str) -> tuple[str, ...] | None:
    """The directories of the package ``path`` on disk, or ``None`` when it is not a package there.

    Found with the path finder and ``os.path`` alone: nothing is imported and no package code runs,
    so the answer depends only on what is installed. Only an allowed root is looked up -- any other
    import is refused anyway -- so the working directory never changes an answer. Like the index,
    the lookups are cached for one review and cleared when it returns.
    """

    parts = path.split(".")
    if parts[0] not in ALLOWED_IMPORT_ROOTS:
        return None
    try:
        spec = importlib.machinery.PathFinder.find_spec(parts[0])
    except (ImportError, ValueError, OSError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    dirs = tuple(spec.submodule_search_locations)
    for part in parts[1:]:
        dirs = tuple(
            child for child in (os.path.join(base, part) for base in dirs) if os.path.isdir(child)
        )
        if not dirs:
            return None
    return dirs


@functools.cache
def _module_kind(path: str) -> str | None:
    """``"package"``, ``"module"`` (a single-file, extension or built-in module), or ``None`` for
    anything else -- a class, a function, a constant, or nothing installed under that name."""

    global _disk_lookups
    _disk_lookups += 1
    if _disk_lookups > MAX_DISK_LOOKUPS:
        # Each distinct imported name is a filesystem probe; an adversarial source with thousands of
        # distinct names must not turn the review into thousands of disk stats.
        raise SourceReviewError("source exceeds the review module-lookup budget")
    parts = path.split(".")
    if parts[0] == "t9sdk":
        if len(parts) == 1:
            return "package"
        return "module" if len(parts) == 2 and parts[1] in _T7SDK_SUBMODULES else None
    if _package_dirs(path) is not None:
        return "package"
    if len(parts) == 1:
        # Every allowed root not found as a package above is a standard-library module.
        return "module" if path in sys.stdlib_module_names else None
    parent = _package_dirs(".".join(parts[:-1]))
    if parent is not None and any(
        os.path.isfile(os.path.join(base, parts[-1] + suffix))
        for base in parent
        for suffix in _MODULE_SUFFIXES
    ):
        return "module"
    return None


def _names_module(source: str, name: str) -> bool:
    """Whether ``from source import name`` -- or ``.name`` on a chain resolved to ``source`` --
    is a module.

    A submodule on disk is one. Past that the review cannot import ``source`` to look, so a name is
    taken as a module when a single-file module re-exports it under a module's name
    (``typing.types``, ``statistics.random``, ``pandas.core.frame.np``), or when a package
    re-exports an allowed root or its usual alias -- not every module name for a package, because
    ``np.array``, ``np.copy`` and ``np.select`` are functions. A name that repeats its source's own
    name is the function named after its module (``from random import random``) and is not one.
    """

    if _module_kind(f"{source}.{name}") is not None:
        return True
    if name == source.rsplit(".", 1)[-1]:
        return False
    kind = _module_kind(source)
    if kind == "package":
        return name in _ROOT_LIKE_NAMES
    if kind == "module":
        return name in _MODULE_LIKE_NAMES
    return False


def _module_names(tree: ast.Module) -> set[str]:
    """Every local name an import binds to a module."""

    names: set[str] = set()
    for node in _index(tree)[2]:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            for alias in node.names:
                if alias.name != "*" and _names_module(node.module, alias.name):
                    names.add(alias.asname or alias.name)
    return names


def _is_receiver(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    parent = parents.get(id(node))
    return isinstance(parent, ast.Attribute) and parent.value is node


def _module_value_findings(tree: ast.Module, parents: dict[int, ast.AST]) -> list[Finding]:
    """R-MODULE-AS-VALUE: a module may be named only as the receiver of an attribute access.

    ``np.mean``, ``pd.DataFrame`` and ``np.random.default_rng(seed)`` use the module as a receiver.
    Anywhere else -- an assignment (``m = np``), an argument, a container, a return or yield value,
    a lambda body, a conditional, a ``with`` item, a starred or augmented operand, a direct call --
    the module object would travel to a name the receiver rules cannot resolve, and
    ``m = pd; m.core.computation.scope`` would reach what ``pd.core.computation.scope`` may not.
    The same holds for an attribute chain that ends at a module (``m = pd.core``). The ``t9sdk``
    package itself keeps its own, more specific rule.
    """

    t9sdk_names, _ = _module_bindings(tree, "t9sdk")
    modules = _module_names(tree) - t9sdk_names - {"t9sdk"}
    aliases = _import_aliases(tree)
    chains = _module_chains(tree)
    findings: list[Finding] = []
    for node in _walk(tree):
        if isinstance(node, ast.Name) and node.id in modules:
            parent = parents.get(id(node))
            if isinstance(node.ctx, ast.Load):
                if _is_receiver(node, parents):
                    continue
            elif not (isinstance(parent, ast.AugAssign) and parent.target is node):
                continue  # rebinding or deleting the name reads nothing
            findings.append(
                Finding(
                    "introspection",
                    node.lineno,
                    f"{node.id} is an imported module: use it only as {node.id}.<name>, never "
                    "as a value",
                )
            )
        elif (
            isinstance(node, ast.Attribute)
            and id(node) in chains
            and not _is_receiver(node, parents)
        ):
            receiver = node.value
            if isinstance(receiver, ast.Name):
                base = len(aliases[receiver.id].split("."))
            else:
                base = len(chains[id(receiver)])
            chain = chains[id(node)]
            dotted = ".".join(chain)
            if base >= _CHAIN_PREFIX:
                findings.append(
                    Finding(
                        "introspection",
                        node.lineno,
                        f"{dotted}...: a module attribute chain too deep to resolve, used as a "
                        "value",
                    )
                )
            elif _names_module(".".join(chain[:-1]), chain[-1]):
                findings.append(
                    Finding(
                        "introspection",
                        node.lineno,
                        f"{dotted} is a module: use it only as {dotted}.<name>, never as a value",
                    )
                )
    return findings


def _in_class_body(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    scope = parents.get(id(node))
    while scope is not None and not isinstance(
        scope, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.Module)
    ):
        scope = parents.get(id(scope))
    return isinstance(scope, ast.ClassDef)


def _own_method_receivers(tree: ast.Module) -> tuple[set[int], set[str]]:
    """The ``self``/``cls`` name nodes inside methods of classes the submission defines, and the
    method names those classes define.

    The reader/fetch shapes are waived only for ``self.<name>``/``cls.<name>`` where
    ``self``/``cls`` is the first parameter of such a method and ``<name>`` is a method the
    submission itself defines -- not for a plain function's parameter that happens to be called
    ``self``.
    """

    receivers: set[int] = set()
    methods: set[str] = set()
    for node in _walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            methods.add(item.name)
            parameters = [*item.args.posonlyargs, *item.args.args]
            if not parameters or parameters[0].arg not in _SELF_RECEIVERS:
                continue
            first = parameters[0].arg
            stack: list[ast.AST] = list(item.body)
            while stack:
                child = stack.pop()
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    continue  # a nested scope may rebind the name
                if isinstance(child, ast.ClassDef):
                    continue
                if isinstance(child, ast.Name) and child.id == first:
                    receivers.add(id(child))
                stack.extend(ast.iter_child_nodes(child))
    return receivers, methods


def _dataset_module_names(tree: ast.Module) -> set[str]:
    """Names bound to sklearn / statsmodels / scipy (or a submodule), plus their usual aliases."""

    names = set(_DATASET_MODULE_NAMES)
    for node in _walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in DATASET_MODULE_ROOTS:
                    names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            if node.module.split(".")[0] in DATASET_MODULE_ROOTS:
                names.update(alias.asname or alias.name for alias in node.names)
    return names


# --- calls -------------------------------------------------------------------------------------


def _callee_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _keyword(node: ast.Call, name: str) -> ast.expr | None:
    for kw in node.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_string_typed(node: ast.AST, depth: int = 0) -> bool:
    """Whether an expression is a string by its syntax: a str constant, an f-string, a ``+``/``%``/
    ``*`` with a string operand, ``str(...)``, or ``.join``/``.format`` on a string."""

    if depth > 25:
        return False
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Mod):
            return _is_string_typed(node.left, depth + 1)
        if isinstance(node.op, (ast.Add, ast.Mult)):
            return _is_string_typed(node.left, depth + 1) or _is_string_typed(node.right, depth + 1)
        return False
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id == "str":
            return True
        if isinstance(func, ast.Attribute) and func.attr in {"join", "format", "format_map"}:
            receiver = func.value
            if isinstance(receiver, ast.Name) and receiver.id == "str":
                return True
            return _is_string_typed(receiver, depth + 1)
    return False


def _lightgbm_function(func: ast.expr, names: set[str], from_names: dict[str, str]) -> str | None:
    """The LightGBM function ``func`` names: ``lgb.<name>`` or a ``from lightgbm import`` name."""

    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return func.attr if func.value.id in names else None
    if isinstance(func, ast.Name):
        return from_names.get(func.id)
    return None


def _is_model_clone(value: ast.expr) -> bool:
    """``<booster>.model_to_string()``: the documented in-memory route to copy a Booster."""

    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Attribute)
        and value.func.attr == _MODEL_CLONE_METHOD
    )


def _call_findings(tree: ast.Module) -> list[Finding]:
    """Capabilities visible only at a call site: ``input()``, ``.query(<expression string>)``,
    ``operator`` getters with string names, and the LightGBM model/data file loaders."""

    lgb_names, lgb_from = _module_bindings(tree, "lightgbm")
    findings: list[Finding] = []
    for node in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = _callee_name(func)

        # ``input(...)``: only a call of the builtin name; a ``.input`` attribute is allowed.
        if isinstance(func, ast.Name) and func.id in CALL_ONLY_BUILTINS:
            findings.append(
                Finding(CALL_ONLY_BUILTINS[func.id], node.lineno, f"{func.id}(...) reads stdin")
            )

        # ``.query(<expression string>)`` evaluates an expression. A nearest-neighbour
        # ``tree.query(points, k=5)`` takes an array, not a string, and passes.
        if isinstance(func, ast.Attribute) and func.attr == "query":
            expr = node.args[0] if node.args else _keyword(node, "expr")
            if expr is not None and _is_string_typed(expr):
                findings.append(
                    Finding(
                        "dynamic-code",
                        node.lineno,
                        "query(<expression string>) evaluates an expression; use boolean indexing",
                    )
                )

        # ``operator.attrgetter`` / ``methodcaller`` string names (the reference itself is refused
        # by the attribute and import rules; this says what was being reached).
        if name in OPERATOR_GETTERS:
            targets = node.args if name == "attrgetter" else node.args[:1]
            for arg in targets:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    for part in arg.value.split("."):
                        kind = _reclassify_attr(part)
                        if kind is not None:
                            findings.append(Finding(kind, node.lineno, _fetch_detail(name, part)))
                else:
                    findings.append(
                        Finding("introspection", node.lineno, f"{name} with a computed name")
                    )

        # Model and training-data files.
        for kw in node.keywords:
            if kw.arg in ALWAYS_FILE_KWARGS:
                if kw.arg == "model_str" and _is_model_clone(kw.value):
                    continue  # ``Booster(model_str=booster.model_to_string())``: in-memory clone
                findings.append(
                    Finding("file-access", node.lineno, f"{kw.arg}=... loads a model from a file")
                )
            elif kw.arg in STRING_FILE_KWARGS and _is_string_typed(kw.value):
                findings.append(
                    Finding(
                        "file-access",
                        node.lineno,
                        f"{kw.arg}=<path> loads a model from a file; pass an in-memory Booster",
                    )
                )
        function = _lightgbm_function(func, lgb_names, lgb_from)
        if (name == "Booster" or function == "Booster") and len(node.args) > 2:
            findings.append(
                Finding("file-access", node.lineno, "Booster(...) with a positional model_file")
            )
        if function == "Dataset":
            # Only LightGBM's Dataset: a team's own ``Dataset('train', xs)`` class is clean.
            data = node.args[0] if node.args else _keyword(node, "data")
            if data is not None and _is_string_typed(data):
                findings.append(
                    Finding("file-access", node.lineno, "Dataset(<path>) loads data from a file")
                )
        if function in _LGBM_INIT_MODEL_POSITION:
            position = _LGBM_INIT_MODEL_POSITION[function]
            if len(node.args) > position and _is_string_typed(node.args[position]):
                findings.append(
                    Finding(
                        "file-access",
                        node.lineno,
                        f"{function}(...) with a positional init_model path",
                    )
                )
    return findings


def _clock_constructor_findings(tree: ast.Module) -> list[Finding]:
    """``np.datetime64("now")`` / ``pd.Timestamp("now")`` / ``pd.to_datetime("now")`` read the clock
    through a literal argument, not an attribute."""

    findings: list[Finding] = []
    for node in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        attr = _callee_name(node.func)
        if attr not in _CLOCK_CONSTRUCTORS or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if first.value.strip().lower() in _CLOCK_ARGS:
                findings.append(Finding("clock-read", node.lineno, f"{attr}({first.value!r})"))
    return findings


def _date_constructor_findings(tree: ast.Module) -> list[Finding]:
    """``pd.Timestamp(2022, 6, 14)`` / ``datetime.date(2022, 6, 14)`` / ``Timestamp(year=2022)``:
    a calendar date hardcoded as integers rather than as a ``YYYY-MM-DD`` string."""

    findings: list[Finding] = []
    for node in _walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _callee_name(node.func)
        if name not in _DATE_CONSTRUCTORS:
            continue
        integers = sum(
            1
            for arg in node.args
            if isinstance(arg, ast.Constant)
            and isinstance(arg.value, int)
            and not isinstance(arg.value, bool)
        )
        if integers >= 2 or any(kw.arg == "year" for kw in node.keywords):
            findings.append(
                Finding("date-literal", node.lineno, f"{name}(...) builds a date from integers")
            )
    return findings


# --- the two packages a strategy calls into ----------------------------------------------------


def _t9sdk_findings(tree: ast.Module, parents: dict[int, ast.AST]) -> list[Finding]:
    """``t9sdk`` (or a name bound by ``import t9sdk as x``) may appear only as ``t9sdk.<public>``.

    As a value -- an assignment's right-hand side, a call argument, a container element, a return
    value, a ``getattr`` target -- the package object would let an alias reach ``t9sdk.rpc`` /
    ``t9sdk.remote``, which hold the broker channel; so any such use is refused, as is an attribute
    access to a name outside :data:`T7SDK_PUBLIC`.
    """

    names, _ = _module_bindings(tree, "t9sdk")
    names.add("t9sdk")
    findings: list[Finding] = []
    for node in _walk(tree):
        if not (isinstance(node, ast.Name) and node.id in names):
            continue
        parent = parents.get(id(node))
        if isinstance(parent, ast.Attribute) and parent.value is node:
            if parent.attr not in T7SDK_PUBLIC:
                findings.append(
                    Finding(
                        "forbidden-import",
                        node.lineno,
                        f"t9sdk.{parent.attr} is outside the public SDK (the t9sdk exports plus "
                        "t9sdk.api / t9sdk.helpers / t9sdk.validate)",
                    )
                )
            continue
        findings.append(
            Finding(
                "forbidden-import",
                node.lineno,
                f"{node.id} (the t9sdk package) may be used only as t9sdk.<public name>, never as "
                "a value",
            )
        )
    return findings


def _lightgbm_findings(tree: ast.Module) -> list[Finding]:
    """An attribute of a name bound to ``lightgbm`` must be in :data:`LIGHTGBM_PUBLIC`."""

    names, _ = _module_bindings(tree, "lightgbm")
    findings: list[Finding] = []
    for node in _walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in names
            and node.attr not in LIGHTGBM_PUBLIC
        ):
            findings.append(
                Finding(
                    "forbidden-import",
                    node.lineno,
                    f"lightgbm.{node.attr} is outside the permitted LightGBM API (train, cv, "
                    "Dataset, Booster, the LGBM* estimators and the callbacks)",
                )
            )
    return findings


# --- format strings ----------------------------------------------------------------------------

_FIELD_PATH = re.compile(r"([^.\[]*)((?:\.[^.\[]+|\[[^\]]+\])*)")
_FIELD_PART = re.compile(r"\.([^.\[]+)|\[([^\]]+)\]")


def _format_spec_is_safe(spec: str) -> bool:
    return "{" not in spec and "}" not in spec and not _SPEC_DIGIT_RUN.search(spec)


def _field_part_reaches(part: str) -> bool:
    return part.startswith("_") or _reclassify_attr(part) is not None


def _format_reaches_capability(fmt: str, depth: int = 0) -> bool:
    """Whether a format string has a field whose attribute/item path reaches a capability.

    Format can only getattr and getitem, never call, so ``'{0.symbol}'`` and ``'{s[gross]:.3f}'``
    reach nothing that plain syntax cannot. A field is refused only when a part of its path after
    the argument is ``_``-prefixed (every dunder included) or a capability name --
    ``'{0.__class__}'``, ``'{0.__init__.__globals__}'``, ``'{0.os}'`` -- including a field nested
    in a format spec (``'{0:{1.__class__}}'``). A malformed field path is refused.
    """

    if depth > 3:
        return False
    try:
        parsed = list(string.Formatter().parse(fmt))
    except (ValueError, IndexError):
        return False
    for _literal, field_name, spec, _conversion in parsed:
        if field_name:
            match = _FIELD_PATH.fullmatch(field_name)
            if match is None:
                return True
            for attribute, key in _FIELD_PART.findall(match.group(2)):
                # A getitem key cannot reach an attribute: only the ``_``-prefix rule applies.
                if attribute and _field_part_reaches(attribute):
                    return True
                if key and key.startswith("_"):
                    return True
        if spec and "{" in spec and _format_reaches_capability(spec, depth + 1):
            return True
    return False


def _format_findings(tree: ast.Module, folder: _Folder) -> list[Finding]:
    """``.format``/``.format_map`` on a format string whose field reaches a capability.

    Checked on the attribute, called or not, so a bound alias (``f = '{0.__class__}'.format``)
    is caught; the receiver is folded first, so ``('{0.__cl' + 'ass__}').format`` is too; and the
    unbound ``str.format('{0.__class__}', x)`` form is checked on its first argument.
    """

    findings: list[Finding] = []
    for node in _walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in FORMAT_METHODS:
            fmt = folder.value(node.value)
            if isinstance(fmt, str) and _format_reaches_capability(fmt):
                findings.append(
                    Finding(
                        "introspection",
                        node.lineno,
                        f".{node.attr} on a format string whose field reaches a capability",
                    )
                )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in FORMAT_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "str"
            and node.args
        ):
            fmt = folder.value(node.args[0])
            if isinstance(fmt, str) and _format_reaches_capability(fmt):
                findings.append(
                    Finding(
                        "introspection",
                        node.lineno,
                        f"str.{node.func.attr}(...) with a field that reaches a capability",
                    )
                )
    return findings


# --- constant folding --------------------------------------------------------------------------


class _Over:
    """The marker for a fold whose result would exceed :data:`MAX_FOLD_CHARS`."""


_OVER = _Over()
_CONVERSIONS = {ord("r"): "r", ord("s"): "s", ord("a"): "a"}


def _format_one(content: object, spec: str, conversion: str | None) -> str | None:
    """``format(content!conversion, spec)`` exactly as Python would, or ``None``.

    A spec with a nested field or a four-digit width/precision is not evaluated, so one piece is
    bounded by its content plus 999 characters.
    """

    if not _format_spec_is_safe(spec):
        return None
    try:
        if conversion == "r":
            content = repr(content)
        elif conversion == "s":
            content = str(content)
        elif conversion == "a":
            content = ascii(content)
        elif conversion is not None:
            return None
        return format(content, spec)
    except (ValueError, TypeError, OverflowError):
        return None


def _render_formatted(value: ast.FormattedValue, content: object) -> str | None:
    spec = ""
    if value.format_spec is not None:
        if not isinstance(value.format_spec, ast.JoinedStr):
            return None
        parts: list[str] = []
        for part in value.format_spec.values:
            if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                return None
            parts.append(part.value)
        spec = "".join(parts)
    conversion = None if value.conversion == -1 else _CONVERSIONS.get(value.conversion, "?")
    return _format_one(content, spec, conversion)


def _format_string(
    fmt: str, args: Sequence[object], kwargs: dict[str, object]
) -> str | _Over | None:
    """``fmt.format(*args, **kwargs)`` evaluated field by field, stopping past the fold cap.

    Field reuse (``'{0}{0}{0}...'``) is what amplifies a fold, so the running length is checked
    after every piece and an oversized result is never built.
    """

    try:
        parsed = list(string.Formatter().parse(fmt))
    except (ValueError, IndexError):
        return None
    pieces: list[str] = []
    total = 0
    automatic = 0
    numbering: str | None = None
    for literal, field_name, spec, conversion in parsed:
        if literal:
            pieces.append(literal)
            total += len(literal)
        if field_name is not None:
            if "." in field_name or "[" in field_name:
                return None
            content: object
            if field_name == "":
                if numbering == "manual" or automatic >= len(args):
                    return None
                numbering, content = "automatic", args[automatic]
                automatic += 1
            elif field_name.isdecimal():
                if numbering == "automatic" or int(field_name) >= len(args):
                    return None
                numbering, content = "manual", args[int(field_name)]
            elif field_name in kwargs:
                content = kwargs[field_name]
            else:
                return None
            piece = _format_one(content, spec or "", conversion)
            if piece is None:
                return None
            pieces.append(piece)
            total += len(piece)
        if total > MAX_FOLD_CHARS:
            return _OVER
    return "".join(pieces)


def _percent_string(fmt: str, values: Sequence[object]) -> str | _Over | None:
    """``fmt % tuple(values)`` evaluated directive by directive, stopping past the fold cap."""

    pieces: list[str] = []
    total = 0
    position = 0
    index = 0
    for match in _PERCENT_DIRECTIVE.finditer(fmt):
        literal = fmt[position : match.start()]
        if "%" in literal:
            return None
        pieces.append(literal)
        total += len(literal)
        position = match.end()
        mapping, width, precision, conversion = match.groups()
        if mapping is not None or width == "*" or precision == "*":
            return None
        if (width and len(width) > 3) or (precision and len(precision) > 3):
            return None
        try:
            if conversion == "%":
                piece = match.group(0) % ()
            elif index < len(values):
                piece = match.group(0) % (values[index],)
                index += 1
            else:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        pieces.append(piece)
        total += len(piece)
        if total > MAX_FOLD_CHARS:
            return _OVER
    tail = fmt[position:]
    if "%" in tail or index != len(values):
        return None
    if total + len(tail) > MAX_FOLD_CHARS:
        return _OVER
    pieces.append(tail)
    return "".join(pieces)


class _Folder:
    """Every constant string/bytes expression in a tree, folded once, bottom-up and bounded.

    Closes the piecewise-literal routes: ``'BT' + 'C'``, ``''.join(['B', 'T', 'C'])``,
    ``bytes.fromhex('425443').decode()``, ``'{}{}{}'.format('B', 'T', 'C')``,
    ``'%s%s' % ('BT', 'C')``, ``chr(66) + chr(84) + chr(67)``, ``bytes([66, 84, 67])`` and
    constant f-strings. The traversal is iterative and each node is folded once, so neither a deep
    expression nor a re-folded subtree costs more than linear work; every intermediate result is
    capped at :data:`MAX_FOLD_CHARS` (past it the value is unknown to its parents and recorded in
    :attr:`over`), and the total produced is capped at :data:`MAX_FOLD_BUDGET` (past it folding
    stops and :attr:`exhausted_at` is set). Both caps are reported as ``embedded-data``.
    """

    def __init__(self, tree: ast.AST) -> None:
        self.values: dict[int, str | bytes | _Over] = {}
        self.folded: list[ast.AST] = []
        self.over: list[ast.AST] = []
        self.spent = 0
        self.exhausted_at: int | None = None
        # Reverse breadth-first order puts every child before its parent: a bottom-up pass with no
        # recursion and no second traversal.
        for node in reversed(_walk(tree)):
            if self.exhausted_at is not None:
                break
            self._settle(node)

    def value(self, node: ast.AST) -> str | bytes | None:
        result = self.values.get(id(node))
        return result if isinstance(result, (str, bytes)) else None

    def joined_text(self, node: ast.JoinedStr) -> str:
        """An f-string's text for the literal checks; a non-constant part becomes a NUL sentinel
        that no pattern matches, so ``f"cut {x} 2022-06-14"`` still shows its date."""

        pieces: list[str] = []
        rendered_total = 0
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                pieces.append(part.value)
            elif isinstance(part, ast.FormattedValue) and rendered_total <= MAX_FOLD_CHARS:
                # Rendering is capped: past MAX_FOLD_CHARS of rendered fields the rest stay
                # sentinels, so ``{'x':>999}`` repeated cannot amplify the reviewer's work.
                content = self._content(part.value)
                rendered = None if content is _MISSING else _render_formatted(part, content)
                if rendered is not None:
                    rendered_total += len(rendered)
                pieces.append("\x00" if rendered is None else rendered)
            else:
                pieces.append("\x00")
        return "".join(pieces)

    def _settle(self, node: ast.AST) -> None:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, bytes)):
                self.values[id(node)] = node.value
            return
        if not isinstance(node, (ast.BinOp, ast.Call, ast.JoinedStr)):
            return
        result = self._compute(node)
        if result is None:
            return
        if isinstance(result, _Over):
            self.values[id(node)] = result
            self.over.append(node)
            return
        self.spent += len(result)
        if self.spent > MAX_FOLD_BUDGET:
            self.exhausted_at = getattr(node, "lineno", 0)
            return
        self.values[id(node)] = result
        if not isinstance(node, ast.JoinedStr):
            self.folded.append(node)

    def _content(self, node: ast.AST) -> object:
        if isinstance(node, ast.Constant):
            return node.value
        folded = self.value(node)
        return folded if folded is not None else _MISSING

    def _argument(self, node: ast.AST) -> object:
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float)):
            return node.value
        folded = self.value(node)
        return folded if isinstance(folded, str) else _MISSING

    def _compute(self, node: ast.AST) -> str | bytes | _Over | None:
        if isinstance(node, ast.JoinedStr):
            return self._joined(node)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Add):
                left, right = self.value(node.left), self.value(node.right)
                if (isinstance(left, str) and isinstance(right, str)) or (
                    isinstance(left, bytes) and isinstance(right, bytes)
                ):
                    if len(left) + len(right) > MAX_FOLD_CHARS:
                        return _OVER
                    return left + right
                return None
            if isinstance(node.op, ast.Mod):
                fmt = self.value(node.left)
                if not isinstance(fmt, str):
                    return None
                elements = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
                values = [self._argument(element) for element in elements]
                if any(value is _MISSING for value in values):
                    return None
                return _percent_string(fmt, values)
            return None
        if isinstance(node, ast.Call):
            return self._call(node)
        return None

    def _joined(self, node: ast.JoinedStr) -> str | _Over | None:
        # Constness first: an f-string with any non-constant part is not folded at all, so a long
        # literal prefix before a ``{n}`` field is never misreported as an over-cap assembly.
        for part in node.values:
            if isinstance(part, ast.FormattedValue) and self._content(part.value) is _MISSING:
                return None
            if not isinstance(part, (ast.Constant, ast.FormattedValue)):
                return None
        pieces: list[str] = []
        total = 0
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                piece: str | None = part.value
            elif isinstance(part, ast.FormattedValue):
                content = self._content(part.value)
                piece = None if content is _MISSING else _render_formatted(part, content)
            else:
                piece = None
            if piece is None:
                return None
            total += len(piece)
            if total > MAX_FOLD_CHARS:
                return _OVER
            pieces.append(piece)
        return "".join(pieces)

    def _call(self, node: ast.Call) -> str | bytes | _Over | None:
        func = node.func
        if isinstance(func, ast.Name):
            if node.keywords or len(node.args) != 1:
                return None
            arg = node.args[0]
            if func.id == "chr":
                if isinstance(arg, ast.Constant) and type(arg.value) is int:
                    if 0 <= arg.value < 0x110000:
                        return chr(arg.value)
                return None
            if func.id == "str":
                folded = self.value(arg)
                if isinstance(folded, str):
                    return folded
                if isinstance(arg, ast.Constant) and type(arg.value) in (int, float):
                    try:
                        text = str(arg.value)
                    except ValueError:
                        return None
                    return _OVER if len(text) > MAX_FOLD_CHARS else text
                return None
            if func.id == "bytes" and isinstance(arg, (ast.List, ast.Tuple)):
                if len(arg.elts) > MAX_FOLD_CHARS:
                    return _OVER
                values = [
                    elt.value
                    for elt in arg.elts
                    if isinstance(elt, ast.Constant) and type(elt.value) is int
                ]
                if len(values) == len(arg.elts) and all(0 <= value < 256 for value in values):
                    return bytes(values)
            return None
        if not isinstance(func, ast.Attribute):
            return None
        if func.attr == "join":
            separator = self.value(func.value)
            if not isinstance(separator, str) or len(node.args) != 1 or node.keywords:
                return None
            container = node.args[0]
            if not isinstance(container, (ast.List, ast.Tuple, ast.Set)):
                return None
            parts = [self.value(element) for element in container.elts]
            strings = [part for part in parts if isinstance(part, str)]
            if not parts or len(strings) != len(parts):
                return None
            total = sum(len(part) for part in strings) + len(separator) * (len(strings) - 1)
            if total > MAX_FOLD_CHARS:
                return _OVER
            return separator.join(strings)
        if func.attr == "fromhex":
            text = self.value(node.args[0]) if len(node.args) == 1 else None
            if not isinstance(text, str):
                return None
            if len(text) // 2 > MAX_FOLD_CHARS:
                return _OVER
            try:
                return bytes.fromhex(text)
            except ValueError:
                return None
        if func.attr == "decode":
            base = self.value(func.value)
            if not isinstance(base, bytes):
                return None
            if len(base) > MAX_FOLD_CHARS:
                return _OVER  # checked on the input, before any decoding work
            encoding = "utf-8"
            if node.args:
                first = node.args[0]
                if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                    return None
                encoding = first.value
            try:
                if codecs.lookup(encoding).name not in _FOLD_CODECS:
                    return None
                text = base.decode(encoding, "strict")
            except (LookupError, UnicodeDecodeError, ValueError, TypeError):
                return None
            return _OVER if len(text) > MAX_FOLD_CHARS else text
        if func.attr == "format":
            fmt = self.value(func.value)
            if not isinstance(fmt, str) or any(kw.arg is None for kw in node.keywords):
                return None
            args = [self._argument(arg) for arg in node.args]
            kwargs = {kw.arg: self._argument(kw.value) for kw in node.keywords if kw.arg}
            if any(arg is _MISSING for arg in args) or any(
                value is _MISSING for value in kwargs.values()
            ):
                return None
            return _format_string(fmt, args, kwargs)
        return None


def _fold(node: ast.AST) -> str | bytes | None:
    """The folded value of one expression (``None`` if not constant or past the cap)."""

    try:
        return _Folder(node).value(node)
    finally:
        _index.cache_clear()


def _fold_findings(folder: _Folder, asset_upper: frozenset[str]) -> list[Finding]:
    """Run the literal checks on folded piecewise literals, and report the fold caps.

    The asset, date and epoch checks catch a ticker or date assembled from pieces; the embedded-data
    checks catch a payload split across literals that each stay under the limits, a constant
    assembled past :data:`MAX_FOLD_CHARS`, and a source whose folding exhausts the budget.
    """

    findings: list[Finding] = [
        Finding(
            "embedded-data",
            node.lineno,
            f"a constant assembled past {MAX_FOLD_CHARS} characters",
        )
        for node in folder.over
    ]
    if folder.exhausted_at is not None:
        findings.append(
            Finding(
                "embedded-data",
                folder.exhausted_at,
                f"constant assembly exceeds the review's folding budget ({MAX_FOLD_BUDGET} chars)",
            )
        )
    for node in folder.folded:
        folded = folder.value(node)
        line = node.lineno
        if isinstance(folded, bytes):
            if len(folded) > MAX_DECODED_BYTES:
                findings.append(
                    Finding("embedded-data", line, f"assembled bytes of {len(folded)} bytes")
                )
            folded = folded.decode("latin-1")
        if not folded:
            continue
        if PATH_LITERAL.search(folded):
            findings.append(
                Finding("path-literal", line, f"{folded[:60]!r} assembles a filesystem path")
            )
        findings.extend(
            Finding("date-literal", line, m.group(0)) for m in DATE_ANYWHERE.finditer(folded)
        )
        if folded not in SDK_FIELD_NAMES and _asset_match(folded, asset_upper):
            findings.append(Finding("asset-literal", line, folded[:60]))
        if EPOCH_MS.match(folded) or EPOCH_S.match(folded):
            findings.append(Finding("epoch-literal", line, folded))
        if _decodes_to_bytes(folded) > MAX_DECODED_BYTES:
            findings.append(Finding("embedded-data", line, "assembled string decodes to a blob"))
        tokens = _numeric_tokens_in(folded)
        if tokens > MAX_NUMERIC_LITERALS:
            findings.append(Finding("embedded-data", line, f"{tokens} numbers in assembled text"))
    return findings


# --- literals ----------------------------------------------------------------------------------


def _benchmark_exempt_nodes(tree: ast.Module) -> set[int]:
    """Ids of the ``"BTC"``/``"ETH"`` constants that are the first argument to ``.benchmark(...)``.

    The one carve-out in the asset-literal rule: ``ctx.benchmark("BTC", "close", hours=24)`` names a
    role, not a ticker. Only the first positional argument of a call to an attribute named
    ``benchmark`` qualifies, and only for the exact role names.
    """

    exempt: set[int] = set()
    for node in _walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "benchmark" or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and first.value in _BENCHMARK_ROLES:
            exempt.add(id(first))
    return exempt


def _docstring_nodes(tree: ast.Module) -> set[int]:
    """The ``Constant`` nodes that are genuine docstrings, by identity.

    Only the first statement of a module, function or class counts, which makes this an exclusion
    rather than a hole. It suppresses only the path-literal rule: a docstring saying "long/short" is
    prose, not a path, but one carrying a date or a ticker is still caught.
    """

    exempt: set[int] = set()
    for node in _walk(tree):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            exempt.add(id(first.value))
    return exempt


def _decodes_to_bytes(text: str) -> int:
    stripped = text.strip()
    if len(stripped) < 32:
        return 0
    try:
        if re.fullmatch(r"[0-9a-fA-F]+", stripped) and len(stripped) % 2 == 0:
            return len(bytes.fromhex(stripped))
        return len(base64.b64decode(stripped, validate=True))
    except (ValueError, TypeError):
        return 0


def _numeric_tokens_in(text: str) -> int:
    if len(text) < 32 or not NUMERIC_STRING.match(text):
        return 0
    return len(NUMERIC_TOKEN.findall(text))


def _numeric_constants_in(node: ast.AST) -> int:
    return sum(
        1
        for child in ast.walk(node)
        if isinstance(child, ast.Constant)
        and isinstance(child.value, (int, float))
        and not isinstance(child.value, bool)
    )


def _outermost_containers(tree: ast.AST) -> list[ast.AST]:
    """Every container literal not itself inside another container literal.

    Counting per outermost container closes the nesting route, in which ten lists of fifty numbers
    would each clear a sixty-four-per-container bound while carrying five hundred numbers together.
    The outermost container owns its whole subtree's count. One iterative pass that stops
    descending at a container, so every node is visited once here and once more when its outermost
    container is counted.
    """

    outermost: list[ast.AST] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, _CONTAINERS):
            outermost.append(node)
            continue
        stack.extend(ast.iter_child_nodes(node))
    return outermost


def _asset_match(text: str, asset_upper: frozenset[str]) -> bool:
    """Whether ``text`` is a ticker reference: a ``<base>USDT`` shape, or a base asset (case-
    insensitively), of two characters or more; single characters are pandas units and frequencies
    (``'h'``, ``'W'``, ``'D'``; R-REVIEW-HONEST-PATTERNS). Naming an asset by any spelling is
    forbidden; known limitations are recorded by the organizer. The field carve-out and the
    benchmark exemption are applied by the caller."""

    if len(text) < 2:
        return False
    if SYMBOL_ANYWHERE.search(text):
        return True
    upper = text.upper()
    if upper.endswith("USDT") and upper[:-4] in asset_upper:
        return True
    return upper in asset_upper


def _string_findings(
    node: ast.Constant | ast.JoinedStr,
    text: str,
    *,
    asset_upper: frozenset[str],
    path_exempt: bool,
    asset_exempt: bool,
) -> list[Finding]:
    """Everything one string literal can be caught carrying.

    ``path_exempt`` waives only the path rule: for a docstring nobody reads through ``__doc__``,
    and for the literal pieces of an f-string (whose whole rendered text is checked instead).
    """

    line = node.lineno
    findings: list[Finding] = []
    if not path_exempt and PATH_LITERAL.search(text):
        findings.append(
            Finding(
                "path-literal",
                line,
                f"{text[:60]!r} names a filesystem path; a strategy is a function of the rows it "
                "is handed and never names a file.",
            )
        )
    if _decodes_to_bytes(text) > MAX_DECODED_BYTES:
        findings.append(Finding("embedded-data", line, "string decodes to a data blob"))
    tokens = _numeric_tokens_in(text)
    if tokens > MAX_NUMERIC_LITERALS:
        findings.append(Finding("embedded-data", line, f"{tokens} numbers in one string"))
    findings.extend(Finding("date-literal", line, m.group(0)) for m in DATE_ANYWHERE.finditer(text))
    if not asset_exempt and text not in SDK_FIELD_NAMES and _asset_match(text, asset_upper):
        findings.append(Finding("asset-literal", line, text[:60]))
    return findings


def _bytes_findings(
    node: ast.Constant, value: bytes, *, asset_upper: frozenset[str]
) -> list[Finding]:
    """A bytes literal is held to the same limits and checks as a string.

    The literal *is* a decoded payload, so its length is held to :data:`MAX_DECODED_BYTES`
    directly (``np.frombuffer(b'...')`` turns one into an array); its latin-1 text is then checked
    exactly as a string is -- dates, tickers, paths, hex/base64 and numeric tables.
    """

    findings: list[Finding] = []
    if len(value) > MAX_DECODED_BYTES:
        findings.append(
            Finding("embedded-data", node.lineno, f"bytes literal of {len(value)} bytes")
        )
    findings.extend(
        _string_findings(
            node,
            value.decode("latin-1"),
            asset_upper=asset_upper,
            path_exempt=False,
            asset_exempt=False,
        )
    )
    return findings


# --- the entrypoint ----------------------------------------------------------------------------


def review(source: str, *, asset_names: frozenset[str], sdk_package="t9sdk") -> list[Finding]:
    """Every rule a submitted ``strategy.py`` can be caught breaking by reading it.

    Returns findings rather than raising, so a caller decides what a finding costs; an empty list is
    a pass. Every kind in :data:`REFUSAL_KINDS` refuses, so :func:`passed` is simply "no findings"
    -- but it is named and asked for, which is the one thing V5's gate did not do.

    Fails closed: a source that cannot be parsed or fully reviewed (too long, too deeply nested,
    out of memory) raises :class:`SourceReviewError`; it is never returned as an empty list.
    """

    tree = parse(source)
    if sdk_package not in ("t9sdk", "t10sdk", "t11sdk", "t12sdk", "t13sdk", "t14sdk", "t16sdk", "t27sdk", "t36sdk", "t52sdk", "t53sdk", "t54sdk", "t56sdk", "t58sdk", "t61sdk", "t62sdk", "booksdk"):
        raise ValueError("unsupported strategy SDK")
    if sdk_package != "t9sdk":
        for node in ast.walk(tree):
            if (
                (isinstance(node, ast.Name) and node.id == "t9sdk")
                or (isinstance(node, ast.arg) and node.arg == "t9sdk")
                or (
                    isinstance(node, ast.alias)
                    and (node.name.split(".")[0] == "t9sdk" or node.asname == "t9sdk")
                )
                or (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and node.module.split(".")[0] == "t9sdk"
                )
            ):
                return [
                    Finding(
                        "forbidden-import",
                        node.lineno,
                        f"V{sdk_package[1:-3]} strategies use {sdk_package}",
                    )
                ]
        # Normalize identifiers, never string literals or line locations, to the reviewed ABI.
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == sdk_package:
                node.id = "t9sdk"
            elif isinstance(node, ast.arg) and node.arg == sdk_package:
                node.arg = "t9sdk"
            elif isinstance(node, ast.alias):
                if node.name.split(".")[0] == sdk_package:
                    node.name = "t9sdk" + node.name[len(sdk_package) :]
                if node.asname == sdk_package:
                    node.asname = "t9sdk"
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.split(".")[0] == sdk_package
            ):
                node.module = "t9sdk" + node.module[len(sdk_package) :]
    try:
        return _review_tree(tree, frozenset(name.upper() for name in asset_names))
    except (RecursionError, MemoryError, ValueError, TypeError, OverflowError) as error:
        raise SourceReviewError(
            f"submitted source could not be reviewed: {type(error).__name__}"
        ) from error
    finally:
        _index.cache_clear()
        _package_dirs.cache_clear()
        _module_kind.cache_clear()
        global _disk_lookups
        _disk_lookups = 0


def _review_tree(tree: ast.Module, asset_upper: frozenset[str]) -> list[Finding]:
    parents = _parents(tree)
    # A docstring is exempt from the path rule only while nothing reads ``__doc__``: once it is read
    # (``lgb.train(..., init_model=C.__doc__)``) it is a string like any other.
    doc_read = any(
        (isinstance(node, ast.Attribute) and node.attr == "__doc__")
        or (isinstance(node, ast.Name) and node.id == "__doc__")
        for node in _walk(tree)
    )
    docstrings = set() if doc_read else _docstring_nodes(tree)
    benchmark_exempt = _benchmark_exempt_nodes(tree)
    folder = _Folder(tree)

    findings: list[Finding] = []
    findings.extend(_import_findings(tree))
    getattr_findings, handled = _getattr_findings(tree)
    findings.extend(getattr_findings)
    findings.extend(_name_findings(tree, handled, parents))
    findings.extend(_clock_constructor_findings(tree))
    findings.extend(_date_constructor_findings(tree))
    findings.extend(_call_findings(tree))
    findings.extend(_format_findings(tree, folder))
    findings.extend(_t9sdk_findings(tree, parents))
    findings.extend(_module_value_findings(tree, parents))
    findings.extend(_lightgbm_findings(tree))
    findings.extend(_fold_findings(folder, asset_upper))

    for node in _outermost_containers(tree):
        count = _numeric_constants_in(node)
        if count > MAX_NUMERIC_LITERALS:
            shape = "dict" if isinstance(node, ast.Dict) else "container"
            findings.append(
                Finding("embedded-data", node.lineno, f"{count} numeric literals in one {shape}")
            )

    for node in _walk(tree):
        if isinstance(node, ast.JoinedStr):
            if isinstance(parents.get(id(node)), ast.FormattedValue):
                continue  # a format spec: its parts are checked as constants, its f-string whole
            findings.extend(
                _string_findings(
                    node,
                    folder.joined_text(node),
                    asset_upper=asset_upper,
                    path_exempt=False,
                    asset_exempt=False,
                )
            )
        elif isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                continue
            if isinstance(value, str):
                findings.extend(
                    _string_findings(
                        node,
                        value,
                        asset_upper=asset_upper,
                        path_exempt=id(node) in docstrings
                        or isinstance(parents.get(id(node)), ast.JoinedStr),
                        asset_exempt=id(node) in benchmark_exempt,
                    )
                )
            elif isinstance(value, bytes):
                findings.extend(_bytes_findings(node, value, asset_upper=asset_upper))
            elif isinstance(value, int):
                text = str(value) if value.bit_length() < 64 else ""
                if EPOCH_MS.match(text) or EPOCH_S.match(text):
                    findings.append(Finding("epoch-literal", node.lineno, text))
            elif isinstance(value, float) and value.is_integer() and abs(value) < 1e18:
                text = str(int(value))
                if EPOCH_MS.match(text) or EPOCH_S.match(text):
                    findings.append(Finding("epoch-literal", node.lineno, text))

    return _dedupe(findings)


def _dedupe(findings: Iterable[Finding]) -> list[Finding]:
    seen: set[tuple[str, int, str]] = set()
    ordered: list[Finding] = []
    for finding in findings:
        key = (finding.kind, finding.line, finding.detail)
        if key not in seen:
            seen.add(key)
            ordered.append(finding)
    ordered.sort(key=lambda f: (f.line, f.kind, f.detail))
    return ordered


def refusing(findings: Sequence[Finding]) -> list[Finding]:
    """The subset of ``findings`` that stops a nomination (in V9, all of them)."""

    return [finding for finding in findings if finding.kind in REFUSAL_KINDS]


def passed(findings: Sequence[Finding]) -> bool:
    """What the ``source_review`` gate reads.

    Named rather than inlined at the call site, because the V5 defect was precisely that the call
    site supplied this answer instead of asking for it.
    """

    return not refusing(findings)


def describe(findings: Sequence[Finding]) -> str:
    return "; ".join(f"{f.kind}@{f.line}: {f.detail}" for f in findings)


__all__ = [
    "ALLOWED_IMPORT_ROOTS",
    "DATA_READERS",
    "DATA_WRITERS",
    "FORBIDDEN_SUBMODULES",
    "LIGHTGBM_PUBLIC",
    "MAX_DECODED_BYTES",
    "MAX_NUMERIC_LITERALS",
    "MODULE_ATTR_KINDS",
    "REFUSAL_KINDS",
    "SDK_FIELD_NAMES",
    "T7SDK_PUBLIC",
    "Finding",
    "SourceReviewError",
    "describe",
    "parse",
    "passed",
    "refusing",
    "review",
]
