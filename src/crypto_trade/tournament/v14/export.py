"""A reviewed Git-free V14 kit from neutral SDK primitives and new participant rules.

No earlier kit, prompt, strategy, test, organizer note, roster, data or history is copied.
The transport and numerical SDK retain their reviewed protocol semantics; V14's client,
public policy, namespace, manifest and evidence workflow are separately built and pinned.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path

from crypto_trade.tournament.v9.artifacts import atomic_json, digest

from .contracts import registration_schema
from .design import validate_design
from .paths import private_root
from .policy import public_rules
from .runtime import ROOT, require_runtime
from .transport import RESPONSE_COMPLETION_ALLOWANCE_SECONDS, request_timeout_seconds

SDK_FILES = (
    "__init__.py",
    "api.py",
    "helpers.py",
    "validate.py",
    "identifiers.py",
    "rpc.py",
    "remote.py",
    "worker.py",
    "landlock.py",
    "research.py",
    "risk.py",
)

_RISK_SIZING = '''
def _target_gross(close, *, target, maximum_gross):
    """Scale equal weights to an annualised volatility target.

    A full-gross long-only crypto book draws down past the retained account governor during
    the 2022 bear market, halting the account and leaving every later fold with a measured
    risk of exactly zero. A halted comparator cannot be a risk-matched control, and a halted
    main is not a viable candidate, so every shipped template carries the same volatility
    discipline: size the book to a declared target instead of running full gross.
    """
    import numpy as np

    if not len(close.columns) or len(close) < 48:
        return maximum_gross
    # ctx.bars returns 1h bars, so hourly returns annualise by sqrt(24 * 365).
    hourly = np.log(close).diff().tail(7 * 24).mean(axis=1)
    volatility = float(hourly.std(ddof=1) * np.sqrt(24.0 * 365.0))
    if not np.isfinite(volatility) or volatility <= 0.0:
        return maximum_gross
    return float(min(maximum_gross, target / volatility))
'''

STRATEGY_TEMPLATE = '''"""V14 participant strategy template.

Copy and modify this file to implement your own research strategy.
"""

import numpy as np

from t14sdk import Book, BookLimits, make_valid, stop_from_vol
''' + _RISK_SIZING + '''

def build_strategy(configuration):
    """Build a cross-sectional momentum strategy from configuration."""
    lookback = int(configuration["lookback_hours"])
    horizon = int(configuration["momentum_hours"])
    count = int(configuration["positions"])
    stop_multiple = float(configuration["stop_multiple"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))

    class MomentumStrategy:
        def decide(self, ctx):
            """Rank the universe by trailing momentum and hold the strongest names."""
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=lookback, symbols=universe)
            close = close.dropna(axis=1, how="all")
            if len(close) <= horizon or close.shape[1] < count:
                return Book(())
            score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
            score = score[score != 0.0]
            usable = [symbol for symbol in universe if symbol in score.index]
            if len(usable) < count:
                return Book(())
            returns = np.log(close).diff()
            # ctx.bars returns 1h bars, so this trailing std is an HOURLY volatility.
            # stop_from_vol expects a DAILY volatility and multiplies by sqrt(horizon_days).
            # Passing the hourly figure straight in sized the stop for a 7-hour horizon while
            # the book is held for 7 days: with stop_multiple 3 the stop came out at 0.61 of a
            # single weekly sigma, so it fired about half the time per position per week.
            # Annualise to daily first, then let the helper apply the 7-day horizon.
            hourly_vol = returns.tail(7 * 24).std()
            daily_vol = hourly_vol * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits())
            gross = _target_gross(close, target=target, maximum_gross=maximum_gross)
            limits = BookLimits(gross=max(gross, 0.05))
            return make_valid(
                score,
                universe,
                n=count,
                stops=stops.fillna(0.06),
                limits=limits,
                weighting="equal",
            )

    return MomentumStrategy()
'''

ABLATION_TEMPLATE = (
    '''"""Ablation comparator: equal-weight hold with no signal selection."""

import numpy as np

from t14sdk import Book, BookLimits, make_valid, stop_from_vol
'''
    + _RISK_SIZING
    + '''

def build_strategy(configuration):
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    # Honour the configuration's own stop multiple so a control can be execution-matched to the
    # main. Hardcoding 3.0 made a matched comparison impossible for any team that tuned its stops.
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class EqualWeightHold:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            held = universe[:count]
            if not held:
                return Book(())
            close = ctx.bars("close", hours=32 * 24, symbols=held).dropna(axis=1, how="all")
            gross = _target_gross(close, target=target, maximum_gross=maximum_gross)
            scores = {symbol: 1.0 for symbol in held}
            limits = BookLimits(gross=max(gross, 0.05))
            # Execution-matched to the main. A fixed stop made every control run a different
            # execution than the book it was compared against, so the comparison measured
            # stops as well as signal.
            returns = np.log(close).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits()).fillna(0.06)
            return make_valid(
                scores, universe, n=len(held), stops=stops, limits=limits, weighting="equal"
            )

    return EqualWeightHold()
'''
)

SIMPLE_TEMPLATE = (
    '''"""Risk-matched simple comparator: fixed lookback momentum, equal weights."""

import numpy as np

from t14sdk import Book, BookLimits, make_valid, stop_from_vol
'''
    + _RISK_SIZING
    + '''

def build_strategy(configuration):
    horizon = int(configuration["momentum_hours"])
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    # Honour the configuration's own stop multiple so a control can be execution-matched to the
    # main. Hardcoding 3.0 made a matched comparison impossible for any team that tuned its stops.
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class SimpleMomentum:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=horizon + 24, symbols=universe).dropna(
                axis=1, how="all"
            )
            if len(close) <= horizon or close.shape[1] < count:
                return Book(())
            score = (close.iloc[-1] / close.iloc[-1 - horizon] - 1.0).dropna()
            if len(score) < count:
                return Book(())
            # make_valid ranks by absolute magnitude, so hand it a rank score: strictly positive
            # and order preserving. This keeps the top-`count` momentum names even when they are
            # trending down, because a long-only control is always invested. Filtering to
            # positive momentum instead made the control sit in cash for a quarter of all
            # observations, which silently compared the main against nothing and left the
            # comparison impossible to review.
            ordered = score.sort_values(ascending=False)
            score = {
                symbol: float(len(ordered) - index)
                for index, symbol in enumerate(ordered.index)
            }
            # Size the book that will actually be held, not the whole universe: averaging
            # every listed name understates the volatility of a concentrated selection.
            rank = {symbol: index for index, symbol in enumerate(universe)}
            ranked = sorted(
                score.items(), key=lambda item: (-abs(item[1]), rank.get(item[0], len(rank)))
            )
            chosen = [symbol for symbol, _ in ranked[:count]]
            gross = _target_gross(
                close[chosen], target=target, maximum_gross=maximum_gross
            )
            limits = BookLimits(gross=max(gross, 0.05))
            # Execution-matched to the main, as above.
            returns = np.log(close[chosen]).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits()).fillna(0.06)
            return make_valid(
                score, universe, n=count, stops=stops, limits=limits, weighting="equal"
            )

    return SimpleMomentum()
'''
)

NEGATIVE_TEMPLATE = (
    '''"""Negative control: invert trailing momentum, equal weights."""

import numpy as np

from t14sdk import Book, BookLimits, make_valid, stop_from_vol
'''
    + _RISK_SIZING
    + '''

def build_strategy(configuration):
    horizon = int(configuration["momentum_hours"])
    count = int(configuration["positions"])
    target = float(configuration.get("vol_target", 0.05))
    maximum_gross = float(configuration.get("max_gross", 0.65))
    # Honour the configuration's own stop multiple so a control can be execution-matched to the
    # main. Hardcoding 3.0 made a matched comparison impossible for any team that tuned its stops.
    stop_multiple = float(configuration.get("stop_multiple", 3.0))

    class InvertedMomentum:
        def decide(self, ctx):
            universe = [member.symbol for member in ctx.universe]
            close = ctx.bars("close", hours=horizon + 24, symbols=universe).dropna(
                axis=1, how="all"
            )
            if len(close) <= horizon or close.shape[1] < count:
                return Book(())
            score = (1.0 - close.iloc[-1] / close.iloc[-1 - horizon]).dropna()
            if len(score) < count:
                return Book(())
            # Same reason as the simple control: pass a rank score so the ordering survives
            # make_valid's absolute-magnitude sort, and keep the book fully invested instead of
            # dropping to cash whenever fewer than `count` names qualify.
            ordered = score.sort_values(ascending=False)
            score = {
                symbol: float(len(ordered) - index)
                for index, symbol in enumerate(ordered.index)
            }
            # Size the book that will actually be held, not the whole universe.
            rank = {symbol: index for index, symbol in enumerate(universe)}
            ranked = sorted(
                score.items(), key=lambda item: (-abs(item[1]), rank.get(item[0], len(rank)))
            )
            chosen = [symbol for symbol, _ in ranked[:count]]
            gross = _target_gross(
                close[chosen], target=target, maximum_gross=maximum_gross
            )
            limits = BookLimits(gross=max(gross, 0.05))
            # Execution-matched to the main, as above.
            returns = np.log(close[chosen]).diff()
            daily_vol = returns.tail(7 * 24).std() * np.sqrt(24.0)
            stops = stop_from_vol(daily_vol, stop_multiple, limits=BookLimits()).fillna(0.06)
            return make_valid(
                score, universe, n=count, stops=stops, limits=limits, weighting="equal"
            )

    return InvertedMomentum()
'''
)

MAIN_CONFIGURATION = {
    "lookback_hours": 672,
    "momentum_hours": 168,
    "positions": 5,
    "stop_multiple": 3.0,
    "vol_target": 0.05,
    "max_gross": 0.65,
}
ROBUSTNESS_CONFIGURATIONS = (
    {"lookback_hours": 672, "momentum_hours": 336, "positions": 5, "stop_multiple": 3.0},
    {"lookback_hours": 672, "momentum_hours": 168, "positions": 4, "stop_multiple": 4.0},
    {"lookback_hours": 672, "momentum_hours": 168, "positions": 6, "stop_multiple": 2.0},
    {"lookback_hours": 672, "momentum_hours": 84, "positions": 5, "stop_multiple": 3.0},
)
COMPARATOR_TEMPLATES = {
    # A control differs from the main in its SOURCE only. The host runs every comparator with the
    # main's own configuration, so a participant cannot confound its own falsification test by
    # tuning sizing, position count or stops in one file and not the others. Shipping a partial
    # configuration here made the comparison match only by coincidence: two rounds were lost to
    # controls running 5 names and 3.0 stops against a main at 8 names and 6.0.
    "ablation": ("templates/compare_ablation.py", ABLATION_TEMPLATE),
    "simple": ("templates/compare_simple.py", SIMPLE_TEMPLATE),
    "negative": ("templates/compare_negative.py", NEGATIVE_TEMPLATE),
}


def _template_files(policy):
    """Build the template submission; comparator identities are computed from these exact bytes."""
    files = {
        "templates/strategy.py": STRATEGY_TEMPLATE,
        "templates/configuration.json": json.dumps(
            MAIN_CONFIGURATION, indent=2, sort_keys=True, allow_nan=False
        )
        + "\n",
    }
    for _, (path, content) in COMPARATOR_TEMPLATES.items():
        files[path] = content
    identities = {
        kind: {"source": hashlib.sha256(content.encode()).hexdigest()}
        for kind, (_, content) in COMPARATOR_TEMPLATES.items()
    }
    periods = [item["period"] for item in policy["authorized_periods"]]
    tests, comparators = [], {}
    for kind in policy["required_comparisons"]:
        for index, period in enumerate(periods):
            for cost in policy["cost_multipliers"]:
                identifier = f"{kind}_{index + 1}_cost{int(cost)}"
                tests.append(
                    {
                        "id": identifier,
                        "kind": kind,
                        "stage": "training",
                        "period": period,
                        "cost_multiplier": cost,
                        "risk_metric": "return_volatility",
                        "control": identities[kind],
                        "maximum_relative_risk_difference": policy[
                            "maximum_relative_risk_difference"
                        ],
                        "uncertainty": policy["uncertainty"],
                    }
                )
                path, _ = COMPARATOR_TEMPLATES[kind]
                comparators[identifier] = {"source": path}
    minimum_effect = max(policy["minimum_effects"]["mean_net_return"], 0.0001)
    registration = {
        "schema": "top40-v14-mechanism-v1",
        "mechanism": {
            "compensation": "Cross-sectional momentum compensation for directional trend exposure",
            "constraint": "Weekly long-only top-ranked perpetuals, equal weights, volatility stops",
            "observables": ["BTCUSDT", "ETHUSDT"],
            "costs": "5 bps fee plus 2.5 bps slippage per trade, doubled-cost scenario",
            "failure_regimes": ["sideways markets", "high volatility whipsaw", "flash crash"],
        },
        "components": [
            {
                "id": "momentum_forecast",
                "kind": "forecast",
                "essential": True,
                "claim": "Trailing cross-sectional momentum predicts positive next-week returns",
                # Name the control the host actually executes. The shipped kit measures the
                # ablation/simple/negative comparator templates; declaring a benchmark the
                # organizer never runs leaves the reviewer unable to verify the claim.
                "control": "comparators.risk_matched",
                "prediction": {
                    "metric": "mean_net_return",
                    "direction": "increase",
                    "minimum_effect": minimum_effect,
                    "outcome_horizon_hours": 24,
                    "minimum_information_lag_hours": 0,
                },
                "falsifier": "Momentum-ranked books do not beat risk-matched controls net of costs",
                "tests": tests,
            }
        ],
    }
    files["templates/registration.json"] = (
        json.dumps(registration, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )
    files["templates/comparators.json"] = (
        json.dumps(comparators, indent=2, sort_keys=True, allow_nan=False) + "\n"
    )
    files["templates/robustness.json"] = (
        json.dumps(
            [
                # Point at the participant's own strategy, not the stock template. The host
                # requires every robustness variant to share the main source, so a default of
                # "templates/strategy.py" silently keeps referring to the unedited template
                # after the participant starts editing strategy.py, and every evaluate is then
                # refused for a source mismatch the error message does not explain.
                {"source": "strategy.py", "configuration": configuration}
                for configuration in ROBUSTNESS_CONFIGURATIONS
            ],
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )
    return files


class _PublicSource(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            node.value = node.value.replace("t9sdk.worker", "t14sdk.worker")
        return node

    def generic_visit(self, node):
        node = super().generic_visit(node)
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and not node.body
        ):
            node.body = [ast.Pass()]
        return node

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return None
        return self.generic_visit(node)


_OPEN_INTEREST_REFUSAL = (
    "raise ValueError('open interest is not available in this edition: the upstream source "
    "retains only 30 days of history, so no observation exists for any week of this calendar')"
)


class _OpenInterestRemoved(ast.NodeTransformer):
    """Replace every ``open_interest`` body with an explicit refusal.

    The two OI panels remain in the store ABI for compatibility, but Binance's
    ``openInterestHist`` retains only 30 days, so for a 2021-2026 calendar the panels are empty.
    A method that raises with the reason is honest; returning a frame of NaN invites a
    participant to build a signal on nothing.
    """

    def visit_FunctionDef(self, node):
        if node.name == "open_interest":
            node.body = [ast.parse(_OPEN_INTEREST_REFUSAL).body[0]]
        return node

    def visit_AsyncFunctionDef(self, node):
        if node.name == "open_interest":
            node.body = [ast.parse(_OPEN_INTEREST_REFUSAL).body[0]]
        return node


def _source(path, *, strip_open_interest=False):
    tree = _PublicSource().visit(ast.parse(path.read_text()))
    if strip_open_interest:
        tree = _OpenInterestRemoved().visit(tree)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"


def _transport_contract(round_seconds):
    return dict(
        active_round_seconds=round_seconds,
        response_completion_allowance_seconds=RESPONSE_COMPLETION_ALLOWANCE_SECONDS,
        request_timeout_seconds=request_timeout_seconds(round_seconds),
    )


def _transport_source(round_seconds):
    tree = ast.parse((ROOT / "src/crypto_trade/tournament/v9/sdk/client.py").read_text())
    names = {
        "MAX_MESSAGE",
        "REQUEST_TIMEOUT",
        "MAILBOX_QUEUE_SIZE",
        "_mailbox_directory",
        "_mailbox_response",
        "_mailbox_request",
    }
    body = [
        node
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        or isinstance(node, ast.FunctionDef)
        and node.name in names
        or isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id in names for target in node.targets)
    ]
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "REQUEST_TIMEOUT"
            for target in node.targets
        ):
            node.value = ast.Constant(request_timeout_seconds(round_seconds))
    module = ast.Module(body=body, type_ignores=[])
    for node in ast.walk(module):
        if isinstance(node, ast.Constant) and node.value == "top40-v9-mailbox-response-v1":
            node.value = "top40-v14-mailbox-response-v1"
    return ast.unparse(_PublicSource().visit(module)) + "\n"


def _training_source():
    tree = ast.parse((ROOT / "src/crypto_trade/tournament/v9/eda.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "T9_TRAINING_DATA":
            node.value = "T14_TRAINING_DATA"
    tree = _PublicSource().visit(tree)
    tree = _OpenInterestRemoved().visit(tree)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree) + "\n"


def _write(root, name, content, files, mode=0o444):
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    target.chmod(mode)
    files[name] = hashlib.sha256(target.read_bytes()).hexdigest()


def export_kit(destination, *, design, python=None, synthetic=False):
    require_runtime()
    design = validate_design(design, require_frozen=not synthetic)
    destination = private_root(destination, synthetic=synthetic)
    if destination.resolve() != destination or destination.exists():
        raise ValueError("kit export requires a fresh real destination")
    if python is not None and Path(python) != ROOT / ".venv/bin/python":
        raise ValueError("kit construction uses this worktree's V14 Python only")
    if not synthetic and design["state"] != "frozen":
        raise ValueError("freeze V14 rules before participant export")
    destination.mkdir(parents=True, mode=0o700)
    files = {}
    sdk_source = ROOT / "src/crypto_trade/tournament/v9/sdk"
    for name in SDK_FILES:
        _write(
            destination,
            "t14sdk/" + name,
            _source(sdk_source / name, strip_open_interest=name == "api.py"),
            files,
        )
    round_seconds = design["research_budget"]["active_seconds_per_round"]
    _write(destination, "t14sdk/transport.py", _transport_source(round_seconds), files)
    _write(destination, "t14sdk/client.py", _source(Path(__file__).with_name("client.py")), files)
    _write(destination, "t14data.py", _training_source(), files)
    _write(
        destination,
        "docs/GENERALIZATION.md",
        (ROOT / "tournament/top40-v14/PARTICIPANT-RULES.md").read_text(),
        files,
    )
    _write(
        destination,
        "docs/RULES.json",
        json.dumps(public_rules(design), indent=2, sort_keys=True, allow_nan=False) + "\n",
        files,
    )
    _write(
        destination,
        "docs/REGISTRATION.json",
        json.dumps(registration_schema(), indent=2, allow_nan=False) + "\n",
        files,
    )
    _write(
        destination,
        "docs/WORKFLOW.md",
        (ROOT / "tournament/top40-v14/PARTICIPANT-WORKFLOW.md").read_text(),
        files,
    )
    # Template submission files -- teams copy and modify these to produce a submission.
    for name, content in _template_files(design["evidence_policy"]).items():
        _write(destination, name, content, files)
    _write(
        destination,
        "docs/API.md",
        "# V14 deterministic strategy interface\n\n"
        "Measure yourself with t14 simulate, not with a private backtest: it runs this exact "
        "engine and accounting on the training window, so what it reports is what the host sees.\n"
        "Import Book, Position, Feature, FeatureSet or PipelineStrategy from t14sdk.\n"
        "Define build_strategy(configuration), returning an object with decide(ctx).\n"
        "The context supplies universe, causal bars, funding, notices, previous_book and account.\n"
        "A fit(training) method is called only at the frozen causal refit cutoffs.\n"
        "Return a Book of Position(symbol,weight,stop), where weight is a signed fraction of "
        "account equity and stop is a fractional price distance, including an empty "
        "book when justified.\n"
        "The host owns prices, actual fills, pending exits, cash, funding, stops and risk "
        "governors.\n"
        "For offline research, from t14data import TrainingData; TrainingData() opens only "
        "the supplied clipped mount.\n"
        "Training panels use bar opening timestamps; features become available after their "
        "bar closes. Call TrainingData().summary() for coverage and the trailing realised-"
        "volatility distribution: this universe runs far above equity volatility, so a bound "
        "chosen for equities flattens the whole cross-section instead of trimming an outlier.\n"
        "Open interest is NOT available in this edition: the upstream source retains only 30 "
        "days, so no week of this calendar has an observation and the accessor raises. "
        "Mature labels before fitting.\n"
        "Ranking footgun: make_valid keeps the largest |score| names and signs each weight like "
        "its score, so a raw return longs the biggest winners AND shorts the biggest losers. "
        "For a long-only or best-to-worst book, wrap the score in rank_by_value first: "
        "make_valid(rank_by_value(scores), ...).\n"
        "Controls are execution-matched by construction: comparators.json names a source per "
        "comparison and no configuration, and the host runs every control with your main "
        "configuration. A control therefore differs from your book only in its signal.\n"
        "Use t14 --help and read docs/RULES.json before feedback. No language model calls "
        "occur in trading.\n",
        files,
    )
    launcher = (
        "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
        "sys.path.insert(0,str(Path(__file__).resolve().parent))\n"
        "from t14sdk.client import main\nraise SystemExit(main())\n"
    )
    _write(destination, "t14", launcher, files, mode=0o555)
    _write(
        destination, "bin/t14", launcher.replace(".parent))", ".parents[1]))"), files, mode=0o555
    )
    manifest = dict(
        schema="top40-v14-participant-kit-v1",
        edition="top40-v14",
        design=digest(design),
        classification="synthetic" if synthetic else "production_export",
        python_abi="3.13",
        dependency_lock=hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
        sdk_protocol_abi="retained-causal-weekly-v1",
        transport=_transport_contract(round_seconds),
        files=files,
        participant_strategy_included=False,
        git_history_included=False,
        readiness_evidence=False,
    )
    identity = digest(manifest)
    atomic_json(destination / "manifest.json", manifest | dict(identity=identity))
    (destination / "manifest.json").chmod(0o444)
    return identity


def verify_kit(root, *, design=None):
    root = Path(os.path.abspath(root))
    if root.resolve() != root:
        raise ValueError("participant kit requires a real path")
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or manifest_path.stat().st_nlink != 1:
        raise ValueError("kit manifest requires a regular single-link file")
    manifest = json.loads(manifest_path.read_text())
    identity = manifest.pop("identity")
    if (
        manifest["schema"] != "top40-v14-participant-kit-v1"
        or manifest["edition"] != "top40-v14"
        or digest(manifest) != identity
    ):
        raise ValueError("V14 participant kit manifest changed")
    if design is not None and manifest["design"] != digest(validate_design(design)):
        raise ValueError("participant kit differs from the frozen V14 rules")
    round_seconds = (
        design["research_budget"]["active_seconds_per_round"]
        if design is not None
        else json.loads((root / "docs/RULES.json").read_text())["research_budget"][
            "active_seconds_per_round"
        ]
    )
    policy = (
        design["evidence_policy"]
        if design is not None
        else json.loads((root / "docs/RULES.json").read_text())["evidence_policy"]
    )
    if design is not None and policy is None:
        raise ValueError("freeze the complete evidence policy before a participant export")
    if manifest.get("transport") != _transport_contract(round_seconds):
        raise ValueError("V14 transport wait differs from the frozen active-round budget")
    public_files = {"t14sdk/" + name for name in SDK_FILES} | {
        "t14sdk/transport.py",
        "t14sdk/client.py",
        "t14data.py",
        "t14",
        "bin/t14",
        "docs/GENERALIZATION.md",
        "docs/API.md",
        "docs/RULES.json",
        "docs/REGISTRATION.json",
        "docs/WORKFLOW.md",
    } | set(_template_files(policy).keys())
    if set(manifest["files"]) != public_files:
        raise ValueError("participant kit escaped the reviewed public file allowlist")
    reviewed = {
        "t14sdk/" + name: _source(
            ROOT / "src/crypto_trade/tournament/v9/sdk" / name,
            strip_open_interest=name == "api.py",
        )
        for name in SDK_FILES
    }
    reviewed.update(
        {
            "t14sdk/transport.py": _transport_source(round_seconds),
            "t14sdk/client.py": _source(Path(__file__).with_name("client.py")),
            "t14data.py": _training_source(),
            "docs/GENERALIZATION.md": (
                ROOT / "tournament/top40-v14/PARTICIPANT-RULES.md"
            ).read_text(),
            "docs/REGISTRATION.json": json.dumps(registration_schema(), indent=2, allow_nan=False)
            + "\n",
        }
    )
    for name, content in _template_files(policy).items():
        reviewed[name] = content
    if design is not None:
        reviewed["docs/RULES.json"] = (
            json.dumps(public_rules(design), indent=2, sort_keys=True, allow_nan=False) + "\n"
        )
    if any(
        manifest["files"][name] != hashlib.sha256(value.encode()).hexdigest()
        for name, value in reviewed.items()
    ):
        raise ValueError(
            "participant SDK or public contract differs from the current reviewed source"
        )
    expected = set(manifest["files"]) | {"manifest.json"}
    entries = list(root.rglob("*"))
    if any(path.is_symlink() for path in entries):
        raise ValueError("participant kit contains a symlink alias")
    actual = {str(path.relative_to(root)) for path in entries if not path.is_dir()}
    if actual != expected:
        raise ValueError("participant kit contains missing or unreviewed files")
    for name, expected_hash in manifest["files"].items():
        path = root / name
        if (
            path.resolve() != path
            or not path.is_file()
            or path.stat().st_nlink != 1
            or not path.is_relative_to(root)
        ):
            raise ValueError("participant kit contains an alias or nonregular file")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
            raise ValueError("participant kit file changed")
    return identity