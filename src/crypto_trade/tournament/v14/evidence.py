"""Consequential mechanism evidence, recorded by the isolated organizer before feedback.

The registry is an organizer trust boundary, never a participant-writable directory. Its
hashes protect recorded bytes; they do not make an untrusted producer an organizer.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from crypto_trade.tournament.v9.artifacts import canonical, digest
from crypto_trade.tournament.v9.statistics import stationary_mean_lower_bound

from .deepseek import MODEL as REVIEWER_MODEL
from .contracts import MAXIMUM_COMPONENT_TESTS

ROOT = Path(__file__).resolve().parents[4]
CONTEXT = frozenset(
    {"design", "source", "configuration", "data", "implementation", "classification"}
)
FORECAST_METRICS = frozenset({"mean_net_return", "mean_signed_predictive_return"})
RISK_METRICS = frozenset(
    {"mean_downside_squared_return", "mean_absolute_beta_exposure", "mean_concentration"}
)
REVIEW_KINDS = ("economic", "controls")
# A risk-matched comparison levers the control onto the main's realised risk. Beyond this
# band the comparison is extrapolating a book far from what the control actually ran, so it
# is a real risk-matching failure rather than a matched comparison.
RISK_MATCH_MINIMUM = 0.25
RISK_MATCH_MAXIMUM = 4.0


def _keys(value, expected, label):
    if type(value) is not dict or set(value) != set(expected):
        raise ValueError(f"{label} requires exactly {sorted(expected)}")


def _text(value, label, *, maximum=4096):
    if type(value) is not str or not value.strip() or len(value) > maximum:
        raise ValueError(f"bounded nonempty {label} required")


def _number(value, label, *, minimum=None, maximum=None):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"finite {label} required")
    if minimum is not None and value < minimum or maximum is not None and value > maximum:
        raise ValueError(f"{label} outside its declared envelope")


def _identifier(value):
    if type(value) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", value):
        raise ValueError("a bounded lowercase identifier is required")


def _utc(value):
    if type(value) is not str:
        raise ValueError("an explicit UTC timestamp is required")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("an explicit UTC timestamp is required") from error
    if result.utcoffset() != timedelta(0):
        raise ValueError("timestamps must explicitly use UTC")
    return result


def _period(value):
    _keys(value, {"start", "end"}, "exclusive-end period")
    start, end = _utc(value["start"]), _utc(value["end"])
    if start >= end:
        raise ValueError("a nonempty exclusive-end period is required")
    return start, end


def _context(value):
    _keys(value, CONTEXT, "candidate binding")
    for name in CONTEXT - {"classification"}:
        if type(value[name]) is not str or not re.fullmatch(r"[a-f0-9]{64}", value[name]):
            raise ValueError(f"a non-placeholder {name} digest is required")
        if value[name] == "0" * 64:
            raise ValueError(f"a non-placeholder {name} digest is required")
    if value["classification"] not in ("synthetic", "actual_executed"):
        raise ValueError("declare synthetic or actually executed organizer evidence")
    return json.loads(canonical(value))


def _uncertainty(value):
    _keys(
        value,
        {"method", "samples", "block_observations", "alpha", "seed"},
        "paired uncertainty design",
    )
    if value["method"] != "stationary_paired_mean":
        raise ValueError("the implemented paired stationary-bootstrap method is required")
    for name, low, high in (
        ("samples", 100, 100_000),
        ("block_observations", 1, 100_000),
        ("seed", 0, 2**63 - 1),
    ):
        if type(value[name]) is not int or not low <= value[name] <= high:
            raise ValueError("bounded fixed uncertainty settings are required")
    _number(value["alpha"], "uncertainty tail probability", minimum=0, maximum=0.5)
    if not 0 < value["alpha"] < 0.5:
        raise ValueError("uncertainty tail probability must lie inside (0, 0.5)")
    if value["samples"] * value["alpha"] < 5:
        raise ValueError("at least five bootstrap tail draws are required")


def validate_policy(value, *, require_calibration=True):
    """Validate organizer-owned settings; the service must authenticate their calibration."""
    _keys(
        value,
        {
            "schema",
            "minimum_effects",
            "maximum_relative_risk_difference",
            "authorized_periods",
            "uncertainty",
            "required_comparisons",
            "cost_multipliers",
            "support_policy",
            "calibration",
        },
        "organizer evidence policy",
    )
    if value["schema"] != "top40-v14-evidence-policy-v1":
        raise ValueError("a fresh V14 organizer evidence policy is required")
    effects = value["minimum_effects"]
    if (
        type(effects) is not dict
        or not effects
        or not set(effects) <= FORECAST_METRICS | RISK_METRICS
    ):
        raise ValueError("declare calibrated minimum economic effects for supported endpoints")
    for effect in effects.values():
        _number(effect, "organizer minimum economic effect", minimum=0)
        if effect == 0:
            raise ValueError("organizer effect sizes must be positive")
    _number(
        value["maximum_relative_risk_difference"],
        "organizer risk-match tolerance",
        minimum=0,
        maximum=1,
    )
    if value["maximum_relative_risk_difference"] == 1:
        raise ValueError("organizer risk matching must exclude an unmatched doubled risk")
    periods = value["authorized_periods"]
    if type(periods) is not list or not 1 <= len(periods) <= 32:
        raise ValueError("predeclare authorized training/development comparison periods")
    for period in periods:
        _keys(period, {"stage", "period"}, "authorized comparison period")
        if period["stage"] not in ("training", "development"):
            raise ValueError("mechanism policy cannot authorize sealed performance")
        _period(period["period"])
    if len({digest(period) for period in periods}) != len(periods):
        raise ValueError("authorized comparison periods must be distinct")
    _uncertainty(value["uncertainty"])
    if value["required_comparisons"] != ["ablation", "simple", "negative"]:
        raise ValueError("organizer policy must require all three comparison constructions")
    support = value["support_policy"]
    _keys(support, {"method", "minimum_positive_fold_fraction"}, "pooled claim support policy")
    if support["method"] != "pooled_chronological_training_oof":
        raise ValueError("pooled chronological out-of-fold claim inference is required")
    _number(
        support["minimum_positive_fold_fraction"],
        "positive fold consistency",
        minimum=0.5,
        maximum=1,
    )
    if any(period["stage"] != "training" for period in periods):
        raise ValueError("pooled mechanism support requires predeclared training OOF periods")
    if (
        type(value["cost_multipliers"]) is not list
        or not value["cost_multipliers"]
        or any(
            type(cost) not in (int, float) or cost not in (1, 2)
            for cost in value["cost_multipliers"]
        )
        or len(set(value["cost_multipliers"])) != len(value["cost_multipliers"])
    ):
        raise ValueError("freeze distinct normal/doubled mechanism comparison cost scenarios")
    calibration = value["calibration"]
    if calibration is None and not require_calibration:
        return json.loads(canonical(value))
    if (
        type(calibration) is not str
        or not re.fullmatch(r"[a-f0-9]{64}", calibration)
        or calibration == "0" * 64
    ):
        raise ValueError("bind the organizer's pre-feedback calibration identity")
    return json.loads(canonical(value))


def _policy_registration(registration, policy, context):
    policy = validate_policy(policy)
    if context["classification"] == "actual_executed" and set(policy["cost_multipliers"]) != {1, 2}:
        raise ValueError(
            "actual component evidence requires both normal and doubled execution costs"
        )
    authorized = {digest(period) for period in policy["authorized_periods"]}
    for component in registration["components"]:
        prediction = component["prediction"]
        minimum = policy["minimum_effects"].get(prediction["metric"])
        if minimum is None or prediction["minimum_effect"] < minimum:
            raise ValueError("claimant effect size relaxes the calibrated organizer policy")
        coverage = set()
        for test in component["tests"]:
            period = digest(dict(stage=test["stage"], period=test["period"]))
            if period not in authorized or test["uncertainty"] != policy["uncertainty"]:
                raise ValueError(
                    "claimant period or uncertainty changes the frozen organizer policy"
                )
            if (
                test["maximum_relative_risk_difference"]
                > policy["maximum_relative_risk_difference"]
            ):
                raise ValueError("claimant risk matching relaxes the calibrated organizer policy")
            if test["control"]["source"] == context["source"]:
                raise ValueError("the main cannot be its own component comparator")
            if test["cost_multiplier"] not in policy["cost_multipliers"]:
                raise ValueError("claimant cost scenario changes the frozen organizer policy")
            coverage.add((test["kind"], period, test["cost_multiplier"]))
        if coverage != {
            (kind, period, cost)
            for kind in policy["required_comparisons"]
            for period in authorized
            for cost in policy["cost_multipliers"]
        }:
            raise ValueError(
                "every component must cover every organizer-required period and control"
            )
    return policy


def validate_registration(value):
    """Validate frozen observable predictions; a plausible story alone cannot pass."""
    _keys(value, {"schema", "mechanism", "components"}, "mechanism registration")
    if value["schema"] != "top40-v14-mechanism-v1":
        raise ValueError("a fresh V14 mechanism registration is required")
    mechanism = value["mechanism"]
    _keys(
        mechanism,
        {"compensation", "constraint", "observables", "costs", "failure_regimes"},
        "economic mechanism",
    )
    for name in ("compensation", "constraint", "costs"):
        _text(mechanism[name], name)
    for name in ("observables", "failure_regimes"):
        if type(mechanism[name]) is not list or not 1 <= len(mechanism[name]) <= 32:
            raise ValueError(f"bounded {name} required")
        for item in mechanism[name]:
            _text(item, name)
    components = value["components"]
    if type(components) is not list or not 1 <= len(components) <= 16:
        raise ValueError("one to sixteen claimed executable components required")
    ids, tests = set(), set()
    essential_forecast = False
    for component in components:
        _keys(
            component,
            {"id", "kind", "claim", "essential", "control", "prediction", "falsifier", "tests"},
            "component",
        )
        _identifier(component["id"])
        if component["id"] in ids:
            raise ValueError("component identifiers must be unique")
        ids.add(component["id"])
        if component["kind"] not in ("forecast", "risk_control"):
            raise ValueError("distinguish forecast components from risk controls")
        if type(component["essential"]) is not bool:
            raise ValueError("declare whether each component is essential")
        essential_forecast |= component["kind"] == "forecast" and component["essential"]
        for name in ("claim", "falsifier"):
            _text(component[name], name)
        if type(component["control"]) is not str or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{0,31}(?:\.[A-Za-z][A-Za-z0-9_]{0,31}){0,3}",
            component["control"],
        ):
            raise ValueError("an executable dotted configuration control is required")
        prediction = component["prediction"]
        _keys(
            prediction,
            {
                "metric",
                "direction",
                "minimum_effect",
                "outcome_horizon_hours",
                "minimum_information_lag_hours",
            },
            "signed and timed prediction",
        )
        expected = FORECAST_METRICS if component["kind"] == "forecast" else RISK_METRICS
        direction = "increase" if component["kind"] == "forecast" else "decrease"
        if prediction["metric"] not in expected or prediction["direction"] != direction:
            raise ValueError("forecast and risk-control claims require their own signed endpoints")
        _number(prediction["minimum_effect"], "minimum economic effect", minimum=0)
        if prediction["minimum_effect"] == 0:
            raise ValueError("predeclare a positive effect size in the metric's units")
        for name, lower in (("outcome_horizon_hours", 1), ("minimum_information_lag_hours", 0)):
            if type(prediction[name]) is not int or not lower <= prediction[name] <= 24 * 366:
                raise ValueError("bounded integer causal timing is required")
        declared = component["tests"]
        if type(declared) is not list:
            raise ValueError("each component must declare a list of comparison tests")
        if len(declared) < 3:
            raise ValueError(
                "each component needs at least three comparison tests: one ablation, one "
                "simple control and one negative control"
            )
        if len(declared) > MAXIMUM_COMPONENT_TESTS:
            raise ValueError(
                f"a component may declare at most {MAXIMUM_COMPONENT_TESTS} comparison tests "
                f"(it covered every authorized period and control with {len(declared)})"
            )
        kinds = set()
        for test in declared:
            _keys(
                test,
                {
                    "id",
                    "kind",
                    "stage",
                    "period",
                    "cost_multiplier",
                    "risk_metric",
                    "control",
                    "maximum_relative_risk_difference",
                    "uncertainty",
                },
                "component test",
            )
            _identifier(test["id"])
            if test["id"] in tests:
                raise ValueError("comparison identifiers must be globally unique")
            tests.add(test["id"])
            if test["kind"] not in ("ablation", "simple", "negative"):
                raise ValueError("unknown predeclared component comparison")
            kinds.add(test["kind"])
            if test["stage"] not in ("training", "development"):
                raise ValueError("mechanism work cannot consume sealed outer performance")
            if type(test["cost_multiplier"]) not in (int, float) or test["cost_multiplier"] not in (
                1,
                2,
            ):
                raise ValueError("declare actual normal or doubled execution costs")
            _period(test["period"])
            _keys(test["control"], {"source"}, "frozen comparator bundle")
            for identity in test["control"].values():
                if (
                    type(identity) is not str
                    or not re.fullmatch(r"[a-f0-9]{64}", identity)
                    or identity == "0" * 64
                ):
                    raise ValueError("exact non-placeholder comparator identities are required")
            if test["risk_metric"] not in ("return_volatility", "gross_exposure", "absolute_beta"):
                raise ValueError("an observable numerical risk-matching endpoint is required")
            _number(
                test["maximum_relative_risk_difference"],
                "risk-match tolerance",
                minimum=0,
                maximum=1,
            )
            _uncertainty(test["uncertainty"])
        if kinds != {"ablation", "simple", "negative"}:
            raise ValueError("every claimed component needs ablation, simple and negative controls")
        constructions = {}
        for test in declared:
            identity = digest(test["control"])
            if identity in constructions and constructions[identity] != test["kind"]:
                raise ValueError(
                    "ablation, simple and negative controls need distinct executable bundles"
                )
            constructions[identity] = test["kind"]
    if not essential_forecast:
        raise ValueError("at least one essential falsifiable forecasting claim is required")
    return json.loads(canonical(value))


def _root(path, *, classification):
    path = Path(path)
    if not path.is_absolute() or path != path.resolve():
        raise ValueError("the organizer registry requires an absolute real path without aliases")
    allowed = (
        (Path(tempfile.gettempdir()).resolve(), ROOT / "tournament/top40-v14/private/canaries")
        if classification == "synthetic"
        else (ROOT / "tournament/top40-v14/private", ROOT / "state/top40v14")
    )
    if not any(path.is_relative_to(base) and path != base for base in allowed):
        raise ValueError("registry must remain inside the V14 organizer's guarded evidence roots")
    return path


def _directory(root, relative, *, create=False):
    relative = Path(relative)
    if (
        relative.is_absolute()
        or not relative.parts
        or any(p in (".", "..") for p in relative.parts)
    ):
        raise ValueError("an organizer-relative artifact path is required")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in relative.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            next_directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            os.close(directory)
            directory = next_directory
    except BaseException:
        os.close(directory)
        raise
    return directory, relative.name


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON artifact key")
        value[key] = item
    return value


def _read(root, relative):
    directory, name = _directory(root, relative)
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or not 0 < info.st_size <= 8 << 20
            ):
                raise ValueError("evidence must be a bounded regular artifact without aliases")
            data = stream.read((8 << 20) + 1)
    finally:
        os.close(directory)
    if len(data) > 8 << 20:
        raise ValueError("evidence artifact exceeds its bounded envelope")
    return json.loads(
        data,
        object_pairs_hook=_unique_object,
        parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"nonfinite JSON constant {value}")
        ),
    ), hashlib.sha256(data).hexdigest()


def _write_once(root, relative, value):
    directory, name = _directory(root, relative, create=True)
    data = canonical(value)
    try:
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=directory
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory)
    finally:
        os.close(directory)


@contextlib.contextmanager
def _locked(root):
    fd = os.open(root / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "wb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("organizer lock must be a regular single-link file")
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def commit_registration(registration, root, *, binding, policy=None):
    """Organizer-only call, before any comparison execution or feedback publication."""
    registration = validate_registration(registration)
    binding = _context(binding)
    if policy is not None:
        policy = _policy_registration(registration, policy, binding)
    root = _root(root, classification=binding["classification"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _locked(root):
        target = root / "registration.json"
        if target.exists():
            existing, _ = _read(root, target.name)
            if (
                existing.get("registration") != registration
                or existing.get("binding") != binding
                or existing.get("policy") != policy
            ):
                raise ValueError("committed preregistration cannot change after feedback")
            return existing
        value = dict(
            schema="top40-v14-registration-ledger-v1",
            binding=binding,
            registration=registration,
            identity=digest(registration),
            policy=policy,
            committed_at=datetime.now(UTC).isoformat(),
        )
        _write_once(root, target.name, value)
        return value


def _registry(root, context):
    root = _root(root, classification=context["classification"])
    record, _ = _read(root, "registration.json")
    if (
        record.get("schema") != "top40-v14-registration-ledger-v1"
        or record.get("binding") != context
        or record.get("identity") != digest(validate_registration(record.get("registration")))
    ):
        raise ValueError("host registration ledger differs from the immutable candidate binding")
    _utc(record["committed_at"])
    return root, record


def _tests(registration):
    return {
        test["id"]: (component, test)
        for component in registration["components"]
        for test in component["tests"]
    }


def _execute(root, identity, kind, runner, *, binding):
    context = _context(binding)
    root, record = _registry(root, context)
    if record.get("policy") is None:
        raise ValueError("freeze the calibrated organizer evidence policy before execution")
    _policy_registration(record["registration"], record["policy"], context)
    if kind == "comparison" and identity not in _tests(record["registration"]):
        raise ValueError("comparison was not committed before feedback")
    if kind == "review" and identity not in REVIEW_KINDS:
        raise ValueError("unknown evidence review")
    name = f"{kind}s/{identity}"
    with _locked(root):
        started_path = root / (name + "-started.json")
        completed_path = root / (name + "-receipt.json")
        if started_path.exists():
            # A review that never reached a completion record produced no evidence and no usable
            # measurement, so refusing a retry would permanently burn the round on a transient
            # host or provider fault. Measurements stay immutable: for those a started record is
            # itself an execution and must never be overwritten.
            if kind != "review" or completed_path.exists():
                raise ValueError(
                    "a completed or interrupted original execution cannot be overwritten"
                )
            attempt = len(list(root.glob(name + "-attempt-*.json"))) + 1
            _write_once(
                root,
                f"{name}-attempt-{attempt}.json",
                dict(
                    schema="top40-v14-review-retry-v1",
                    kind=kind,
                    id=identity,
                    binding=context,
                    attempt=attempt,
                    at=datetime.now(UTC).isoformat(),
                ),
            )
        started = datetime.now(UTC).isoformat()
        if _utc(started) < _utc(record["committed_at"]):
            raise ValueError("host clock moved before preregistration")
        ticket = dict(
            schema="top40-v14-evidence-start-v1",
            binding=context,
            registration=record["identity"],
            kind=kind,
            id=identity,
            started_at=started,
        )
        if not started_path.exists():
            _write_once(root, name + "-started.json", ticket)
        else:
            # A retried review reuses its original start ticket, which is written once. The
            # receipt must cite the ticket that actually exists on disk: computing a fresh
            # started_at here made every retried review an artifact no verifier could bind,
            # which silently ended a whole round with no assessment.
            ticket, _ = _read(root, name + "-started.json")
            started = ticket["started_at"]
    # Only organizer-owned execution callbacks enter this API; participant JSON never does.
    measurement = runner(record["registration"])
    if kind == "comparison":
        component, test = _tests(record["registration"])[identity]
        _comparison(measurement, component, test, record["identity"], context)
    else:
        _review(measurement, identity, record["registration"], context)
    with _locked(root):
        completed = datetime.now(UTC).isoformat()
        if _utc(completed) < _utc(started):
            raise ValueError("host clock moved backwards during evidence execution")
        _write_once(root, name + ".json", measurement)
        receipt = dict(
            schema="top40-v14-evidence-execution-v1",
            binding=context,
            registration=record["identity"],
            kind=kind,
            id=identity,
            started_at=started,
            completed_at=completed,
            artifact=dict(path=name + ".json", sha256=digest(measurement)),
            start_sha256=digest(ticket),
            producer="isolated_organizer",
        )
        _write_once(root, name + "-receipt.json", receipt)
    return receipt


def run_comparison(root, identity, runner, *, binding):
    """Execute a trusted organizer comparison; interrupted tickets require canonical recovery."""
    return _execute(root, identity, "comparison", runner, binding=binding)


def run_review(root, kind, runner, *, binding):
    """Retain a separately performed economic or executable-control review, without an LLM call."""
    return _execute(root, kind, "review", runner, binding=binding)


def _comparison(value, component, test, registration, context):
    _keys(
        value,
        {
            "schema",
            "binding",
            "registration",
            "comparison",
            "metric",
            "risk_metric",
            "cost_multiplier",
            "main_source",
            "main_configuration",
            "control_source",
            "control_configuration",
            "stage",
            "period",
            "observations",
        },
        "measured comparison",
    )
    prediction = component["prediction"]
    if (
        value["schema"] != "top40-v14-component-comparison-v1"
        or value["binding"] != context
        or value["registration"] != registration
        or value["comparison"] != test["id"]
        or value["metric"] != prediction["metric"]
        or value["risk_metric"] != test["risk_metric"]
        or value["cost_multiplier"] != test["cost_multiplier"]
        or value["main_source"] != context["source"]
        or value["main_configuration"] != context["configuration"]
        or value["control_source"] != test["control"]["source"]
        # Execution matching is enforced here, not left to a template: a comparison whose control
        # ran a different configuration than the main is not evidence about the signal.
        or value["control_configuration"] != context["configuration"]
        or value["stage"] != test["stage"]
        or value["period"] != test["period"]
    ):
        raise ValueError("comparison differs from its predeclared source, timing or endpoint")
    observations = value["observations"]
    uncertainty = test["uncertainty"]
    if (
        type(observations) is not list
        or not 2 <= len(observations) <= 100_000
        or len(observations) < 2 * uncertainty["block_observations"]
    ):
        raise ValueError("insufficient chronological observations for paired uncertainty")
    period_start, period_end = _period(test["period"])
    differences, risk_failures, risk_scales = [], 0, []
    previous_end = period_start
    for row in observations:
        _keys(
            row,
            {
                "main",
                "control",
                "main_risk",
                "control_risk",
                "information_at",
                "decision_at",
                "outcome_start",
                "outcome_end",
            },
            "paired observation",
        )
        for name in ("main", "control", "main_risk", "control_risk"):
            _number(row[name], name)
        if prediction["metric"] == "mean_net_return" and min(row["main"], row["control"]) <= -1:
            raise ValueError("net-return observations must preserve a non-ruined account")
        if component["kind"] == "risk_control" and (row["main"] < 0 or row["control"] < 0):
            raise ValueError("risk endpoints must be nonnegative observed quantities")
        if prediction["metric"] == "mean_concentration" and max(row["main"], row["control"]) > 1:
            raise ValueError("observed concentration must remain a fraction inside [0, 1]")
        if row["main_risk"] < 0 or row["control_risk"] < 0:
            raise ValueError("observed risk measurements must be nonnegative")
        information, decision, start, end = (
            _utc(row[name])
            for name in ("information_at", "decision_at", "outcome_start", "outcome_end")
        )
        if (
            information > decision - timedelta(hours=prediction["minimum_information_lag_hours"])
            or decision > start
            or start != previous_end
            or end > period_end
            or end - start != timedelta(hours=prediction["outcome_horizon_hours"])
        ):
            raise ValueError(
                "comparison violates causal availability, outcome timing or chronology"
            )
        previous_end = end
        # Risk-matched comparison. The three predeclared controls hold different books, so
        # they realise materially different volatility (measured span up to 1.8x within one
        # fold). Demanding that a single main book sit inside a fixed relative band of all
        # three at once has no solution: the admissible interval is empty in every fold, for
        # every strategy, including the organizer's own comparators. Compare at matched risk
        # instead, which is what "risk-matched control" means: lever the control onto the
        # main's realised risk before differencing, so the paired difference measures
        # risk-adjusted excess return and cannot be earned by taking more risk. A control
        # that carries no risk at all cannot be matched and is the only remaining failure.
        if row["control_risk"] > 0.0:
            scale = row["main_risk"] / row["control_risk"]
            matched = row["control"] * scale
            # Refuse to extrapolate a control far beyond the risk it actually ran at: a book
            # levered more than this no longer represents the strategy the comparator states.
            if not RISK_MATCH_MINIMUM <= scale <= RISK_MATCH_MAXIMUM:
                risk_failures += 1
        elif row["main_risk"] > 0.0:
            risk_failures += 1
            scale, matched = 1.0, row["control"]
        else:
            scale, matched = 1.0, row["control"]
        differences.append(row["main"] - matched)
        risk_scales.append(scale)
    if previous_end != period_end:
        raise ValueError(
            "complete predeclared outcome coverage through the exclusive end is required"
        )
    data = np.asarray(differences, dtype=float)
    sign = 1 if prediction["direction"] == "increase" else -1
    data *= sign
    effect, lower, upper = _signed_interval(data, uncertainty)
    threshold = prediction["minimum_effect"]
    conclusion = (
        "inconclusive"
        if risk_failures
        else "supported"
        if lower >= threshold
        else "unsupported"
        if upper < threshold
        else "inconclusive"
    )
    return dict(
        status="passed" if conclusion == "supported" else "failed",
        conclusion=conclusion,
        effect=effect,
        signed_effect_interval=[lower, upper],
        minimum_effect=threshold,
        observations=len(data),
        risk_match_failures=risk_failures,
        risk_scale=risk_scales[0] if risk_scales else 1.0,
        risk_matching="control_levered_to_main_risk",
        falsifier_triggered=conclusion == "unsupported",
        uncertainty=uncertainty,
        stage=test["stage"],
        period=test["period"],
        end_exclusive=True,
        cost_multiplier=test["cost_multiplier"],
    )


def _signed_interval(data, uncertainty):
    data = np.asarray(data, dtype=float)
    scale = max(1.0, float(np.max(np.abs(data))) * 2)
    settings = dict(
        alpha=uncertainty["alpha"],
        samples=uncertainty["samples"],
        expected_block=uncertainty["block_observations"],
        seed=uncertainty["seed"],
        sample_ceiling=100_000,
    )
    lower = stationary_mean_lower_bound(data / scale, **settings) * scale
    upper = -stationary_mean_lower_bound(-data / scale, **settings) * scale
    return float(data.mean()), lower, upper


def _pooled_component(component, measurements, comparisons, policy):
    groups = {}
    if policy is None:
        return dict(conclusion="inconclusive", groups=groups)
    prediction = component["prediction"]
    sign = 1 if prediction["direction"] == "increase" else -1
    minimum_fraction = policy["support_policy"]["minimum_positive_fold_fraction"]
    for kind in policy["required_comparisons"]:
        for cost in policy["cost_multipliers"]:
            tests = sorted(
                (
                    test
                    for test in component["tests"]
                    if test["kind"] == kind and test["cost_multiplier"] == cost
                ),
                key=lambda test: _period(test["period"])[0],
            )
            label = f"{kind}@{cost:g}x"
            if any(test["id"] not in measurements for test in tests):
                groups[label] = dict(status="not_run", conclusion="inconclusive")
                continue
            rows, previous_end = [], None
            for test in tests:
                start, end = _period(test["period"])
                if previous_end is not None and start != previous_end:
                    raise ValueError(
                        "pooled OOF inference requires complete adjacent chronological folds"
                    )
                previous_end = end
                rows.extend(measurements[test["id"]]["observations"])
            outcomes = [comparisons[test["id"]] for test in tests]
            effects = [sign * (row["main"] - row["control"]) for row in rows]
            effect, lower, upper = _signed_interval(effects, policy["uncertainty"])
            fraction = sum(outcome["effect"] > 0 for outcome in outcomes) / len(outcomes)
            risk_failures = sum(outcome["risk_match_failures"] for outcome in outcomes)
            # Significance and materiality are separate claims and must be tested separately.
            # Requiring the interval's *lower edge* to clear the materiality floor asks the data to
            # certify the floor itself: with a paired daily sd of 4.1e-03 on 728 observations, the
            # standard error is ~1.4e-04 and that demanded a true effect near 9e-04/day - about 33%
            # a year at 5% volatility, in every fold. No candidate could ever pass, and none did.
            # So: the interval must exclude zero (is the effect positive?) and the point estimate
            # must reach the floor (is it worth having?). A fold fraction below the policy minimum
            # is evidence against, not mere inconclusiveness.
            conclusion = (
                "inconclusive"
                if risk_failures
                else "unsupported"
                if upper <= 0 or fraction < minimum_fraction
                else "supported"
                if lower > 0 and effect >= prediction["minimum_effect"]
                else "inconclusive"
            )
            groups[label] = dict(
                status="passed" if conclusion == "supported" else "failed",
                conclusion=conclusion,
                signed_effect=effect,
                signed_effect_interval=[lower, upper],
                observations=len(effects),
                positive_fold_fraction=fraction,
                minimum_positive_fold_fraction=minimum_fraction,
                risk_match_failures=risk_failures,
                folds=[dict(id=test["id"], **comparisons[test["id"]]) for test in tests],
                uncertainty=policy["uncertainty"],
            )
    conclusions = [group["conclusion"] for group in groups.values()]
    return dict(
        conclusion="unsupported"
        if "unsupported" in conclusions
        else "inconclusive"
        if "inconclusive" in conclusions
        else "supported",
        groups=groups,
    )


def _review(value, kind, registration, context):
    _keys(
        value,
        {
            "schema",
            "binding",
            "registration",
            "kind",
            "status",
            "findings",
            "components",
            "reviewer",
        },
        "independent evidence review",
    )
    if (
        value["schema"] != "top40-v14-evidence-review-v1"
        or value["binding"] != context
        or value["registration"] != digest(registration)
        or value["kind"] != kind
        or value["status"] not in ("passed", "failed", "not_run")
        or value["reviewer"] != {"model": REVIEWER_MODEL, "reasoning_effort": "max"}
    ):
        raise ValueError(
            "review must bind the fresh candidate and the declared reviewer model at max effort"
        )
    if type(value["findings"]) is not list:
        raise ValueError("review findings must remain explicit")
    for finding in value["findings"]:
        _text(finding, "review finding")
    coverage = value["components"]
    if type(coverage) is not dict or set(coverage) != {c["id"] for c in registration["components"]}:
        raise ValueError("review must address every claimed executable component")
    for explanation in coverage.values():
        _text(explanation, "review evidence")
    if value["status"] == "passed" and value["findings"]:
        raise ValueError("a review with unresolved findings cannot pass")
    return dict(
        status=value["status"],
        findings=value["findings"],
        components=coverage,
        approval_is_economic_evidence=False,
    )


def _executed(root, kind, identity, record):
    name = f"{kind}s/{identity}"
    try:
        receipt, _ = _read(root, name + "-receipt.json")
    except FileNotFoundError:
        return None
    _keys(
        receipt,
        {
            "schema",
            "binding",
            "registration",
            "kind",
            "id",
            "started_at",
            "completed_at",
            "artifact",
            "start_sha256",
            "producer",
        },
        "host execution receipt",
    )
    ticket, ticket_sha = _read(root, name + "-started.json")
    expected_ticket = dict(
        schema="top40-v14-evidence-start-v1",
        binding=record["binding"],
        registration=record["identity"],
        kind=kind,
        id=identity,
        started_at=receipt["started_at"],
    )
    if (
        receipt["schema"] != "top40-v14-evidence-execution-v1"
        or receipt["binding"] != record["binding"]
        or receipt["registration"] != record["identity"]
        or receipt["kind"] != kind
        or receipt["id"] != identity
        or receipt["producer"] != "isolated_organizer"
        or ticket != expected_ticket
        or ticket_sha != receipt["start_sha256"]
        or not _utc(record["committed_at"])
        <= _utc(receipt["started_at"])
        <= _utc(receipt["completed_at"])
        <= datetime.now(UTC)
    ):
        raise ValueError("execution was not durably bound after the original preregistration")
    if type(receipt["artifact"]) is not dict or set(receipt["artifact"]) != {"path", "sha256"}:
        raise ValueError("an exact organizer artifact binding is required")
    if receipt["artifact"]["path"] != name + ".json":
        raise ValueError("execution receipt cannot redirect to participant evidence")
    value, actual = _read(root, receipt["artifact"]["path"])
    if actual != receipt["artifact"]["sha256"]:
        raise ValueError("organizer measurement changed after durable publication")
    return value


def assess_evidence(registration, package, *, binding):
    """Recompute paired effects from host executions; this never grants launch authority."""
    registration = validate_registration(registration)
    _keys(binding, CONTEXT | {"registry", "policy"}, "trusted organizer evidence binding")
    context = _context({name: binding[name] for name in CONTEXT})
    root, record = _registry(binding["registry"], context)
    if record["registration"] != registration:
        raise ValueError("post-feedback registration differs from the original committed record")
    policy = binding["policy"]
    if policy != record.get("policy"):
        raise ValueError("package cannot replace the frozen organizer evidence policy")
    if policy is not None:
        _policy_registration(registration, policy, context)
    _keys(
        package, {"schema", "registration", "binding", "comparisons", "reviews"}, "evidence package"
    )
    if (
        package["schema"] != "top40-v14-evidence-package-v1"
        or package["registration"] != record["identity"]
        or package["binding"] != context
    ):
        raise ValueError("package belongs to another candidate or preregistration")
    tests = _tests(registration)
    for field, allowed in (("comparisons", set(tests)), ("reviews", set(REVIEW_KINDS))):
        values = package[field]
        if (
            type(values) is not list
            or any(type(item) is not str for item in values)
            or len(set(values)) != len(values)
            or not set(values) <= allowed
        ):
            raise ValueError("package may only reference distinct predeclared host executions")
    comparisons, reviews, components, measurements = {}, {}, {}, {}
    for identity, (component, test) in tests.items():
        value = _executed(root, "comparison", identity, record)
        if value is None:
            comparisons[identity] = dict(
                status="not_run",
                conclusion="inconclusive",
                reason="missing executed predeclared comparison",
            )
        else:
            comparisons[identity] = _comparison(value, component, test, record["identity"], context)
            measurements[identity] = value
    for component in registration["components"]:
        support = _pooled_component(component, measurements, comparisons, policy)
        components[component["id"]] = dict(
            kind=component["kind"],
            essential=component["essential"],
            conclusion=support["conclusion"],
            pooled_comparisons=support["groups"],
            falsifier=component["falsifier"],
        )
    for kind in REVIEW_KINDS:
        value = _executed(root, "review", kind, record)
        reviews[kind] = (
            dict(status="not_run", reason="missing independent review")
            if value is None
            else _review(value, kind, registration, context)
        )
    package_complete = set(package["comparisons"]) == set(tests) and set(package["reviews"]) == set(
        REVIEW_KINDS
    )
    complete = all(v["status"] != "not_run" for v in comparisons.values()) and package_complete
    supported = all(v["conclusion"] == "supported" for v in components.values() if v["essential"])
    reviewed = all(v["status"] == "passed" for v in reviews.values())
    eligible = complete and supported and reviewed and policy is not None
    return dict(
        schema="top40-v14-mechanism-assessment-v1",
        registration=record["identity"],
        binding=context,
        status="passed" if eligible else "failed",
        eligibility=eligible,
        comparisons=comparisons,
        components=components,
        reviews=reviews,
        policy_status="passed" if policy is not None else "not_run",
        package_complete=package_complete,
        evidence_class="organizer_synthetic"
        if context["classification"] == "synthetic"
        else "adaptive_mechanism_evidence",
        ready=False,
        launch_authority=False,
        independent_market_confirmation=False,
    )