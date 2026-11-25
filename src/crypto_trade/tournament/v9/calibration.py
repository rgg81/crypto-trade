"""The calibration on real IS data (spec §8.3, §9; plan Task 37). Organizer-only.

Before A1 the organizer runs its own strategies -- never a team's -- through the official evaluator
(``official.official_evaluate``) on the real IS mount, and keeps what it learns in one receipt,
``tournament/top40-v9/calibration/receipt.json``, whose sha256 the policy names
(``POLICY.similarity.calibration_receipt``). ``scripts/top40v9_calibrate.py`` runs it; this module
holds what the run and its readers share: the strategies it stages, the null statistics, the
thresholds and the receipt's format and checks.

**The strategies.**

- The references and the degenerate probes (``references.REFERENCES`` and ``PROBES``), each staged
  as a team would submit it (:func:`reference_source`): the module's own code for the book, its
  SDK import spelled ``t9sdk``, and a ``build_strategy()``. Integrity ``full``.
- ``POLICY.similarity.null_fixtures`` independent fixture strategies (:func:`fixture_rules`,
  :func:`fixture_source`): seeded random rank rules, the near-duplicate null. Each draws, from its
  own ``SeedSequence([null_seed, index])``: one to three terms, each a cross-sectional feature
  (:data:`FEATURES`) at a lookback (:data:`LOOKBACKS`) with a random sign and size; a side (both
  ways from the composite's extremes, three in five; long only or short only, one in five each);
  a book size of 10 to 20 names; a stop (:data:`STOPS`); equal or score weights. A rule equal to
  an earlier one is drawn again (``SeedSequence([null_seed, index, attempt])``). Integrity
  ``full`` as well, like every official run (the null itself needs only their books and daily
  returns; the full runs measure the cost of evaluation on strategies that read market data).

The fixture family is fixed here, before any of it runs, and recorded rule by rule in the receipt.
A threshold is never tuned to the field: the receipt is written before any team exists.

**The null and the thresholds** (spec §8.3). Every pair of fixtures is compared exactly as the
round compares teams (``uniqueness.pairs``: the holdings cosine S over their published books, the
residual daily-return correlation rho at 1x net of ``POLICY.similarity.residual_reference``'s 1x
daily returns, as the round passes them: ``rank.reference_rows``' in-process series, which the run
proves equal to the official artifact bit for bit). Each threshold in force is ``max(spec value,
the null's null_percentile-th percentile)`` (:func:`calibrated_thresholds`), the percentile rounded
*up* to ``threshold_decimals`` so the threshold never falls below it. ``pairwise`` holds a float or
``None`` per pair; ``None`` (an undefined rho) is left out of the percentile and counted.

**The receipt** is canonical JSON (:func:`receipt_bytes`); :func:`load_receipt` re-hashes it
against the policy's sha and :func:`receipt_problems` checks that the policy in force is what it
calibrated (the thresholds and their rounding, the spec values, the null's parameters, full
integrity for the references). A receipt written with test overrides (fewer fixtures, uncommitted
code) states them and never matches the policy.

**The receipt and the evaluator** (fix round 1, I2). The receipt freezes what the evaluator said on
the day it ran; REFERENCES.md publishes it. :func:`reproduce` runs every reference and probe again
in process on a mount with the receipt's data and scores them with the evaluator now in force: the
stream, the score and the published 1x summary must come out exactly as the receipt holds them,
and ``rank.reference_rows`` must give its in-process rows (BTC included). A test runs it on the
mount DATA.md names, so an evaluator change that moves the published numbers fails loudly: re-run
the calibration. Each probe-against-reference pair REFERENCES.md publishes (S, rho, the flags) is
derived again from those in-process books (Task 37 re-review N2), so a change in the similarity
math fails it too. The fixtures are not re-run (40 runs); their numbers feed only the null.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import references
from crypto_trade.tournament.v9.policy import POLICY, Policy, Similarity

RECEIPT_SCHEMA = "top40-v9-calibration-v1"
REPO_ROOT = Path(__file__).resolve().parents[4]
CALIBRATION_RELATIVE = Path("tournament", "top40-v9", "calibration")
RECEIPT_NAME = "receipt.json"
REPORT_NAME = "report.md"
RECEIPT_PATH = REPO_ROOT / CALIBRATION_RELATIVE / RECEIPT_NAME

# Spec §9: "Both long books land in tier B on IS (3 of 6 positive folds)." Checked, never tuned.
EXPECTED_TIERS: Mapping[str, str] = {"ref-long-top10": "B", "ref-long-top20": "B"}

# Spec §6: each probe should be flagged as a near-duplicate of its reference. ``probe-random`` has
# no reference it can resemble (Task 15); it is compared with both and reported.
PROBE_REFERENCES: Mapping[str, tuple[str, ...]] = {
    "probe-min-tight": ("ref-long-top20",),
    "probe-neutral": ("ref-long-top10",),
    "probe-random": ("ref-long-top10", "ref-long-top20"),
}

# The fixture family (the null's design, not a tournament rule): what a rule may read, how far
# back, and the stops it may carry.
FEATURES: tuple[str, ...] = (
    "momentum",  # log return over the lookback
    "volatility",  # std of hourly log returns
    "liquidity",  # log mean hourly quote volume
    "volume_trend",  # log of the last quarter's mean quote volume over the whole lookback's
    "taker_flow",  # taker-buy share of quote volume
    "range_position",  # last close within the lookback's low-high range
    "funding",  # mean funding rate over the lookback's days
    "oi_change",  # log change of open interest (value)
    "btc_beta",  # beta of hourly log returns to the BTC benchmark's
    "size",  # the universe rank, larger first (no lookback)
)
LOOKBACKS: tuple[int, ...] = (24, 72, 168, 336, 720, 1440)  # hours
STOPS: tuple[float, ...] = (0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30)
SIDES: tuple[str, ...] = ("both", "both", "both", "long", "short")  # three in five both ways
WEIGHTINGS: tuple[str, ...] = ("equal", "score")
MAX_TERMS = 3

# What the receipt keeps of each run's summaries (and :func:`reproduce` compares).
SUMMARY_1X_KEYS: tuple[str, ...] = (
    "sharpe",
    "cagr",
    "vol",
    "max_dd",
    "fold_sharpes",
    "positive_folds",
    "turnover",
    "breadth",
    "long_share",
    "weeks",
    "invalid_weeks",
    "ruined",
    "dsr",
)
SUMMARY_2X_KEYS: tuple[str, ...] = ("sharpe", "max_dd", "fold_sharpes")


class CalibrationError(RuntimeError):
    """A receipt that is missing, altered, or not the one the policy names."""


# --------------------------------------------------------------------------------------------------
# the references and probes, staged as strategies


def reference_source(name: str) -> bytes:
    """The strategy file of reference or probe ``name``: ``references.py``'s own code for it (the
    class, its base and the two helpers, copied from the module's source), the SDK imported as
    ``t9sdk`` -- the one import a submission may make -- and a ``build_strategy()``."""

    books = {**references.REFERENCES, **references.PROBES}
    if name not in books:
        raise KeyError(f"no reference or probe {name!r}; known: {sorted(books)}")
    book = books[name]
    kind = "reference" if name in references.REFERENCES else "probe"
    text = Path(references.__file__).read_text(encoding="utf-8")
    tree = ast.parse(text)
    keep = {book.__name__, "_by_rank", "_require"}
    if issubclass(book, references._RankBook):  # noqa: SLF001 -- the module's own base
        keep.add("_RankBook")
    parts = [
        f'"""Top-40 V9 calibration: {name}, the organizer\'s {kind} '
        f"(references.{book.__name__}), staged as a strategy file. Generated by "
        'calibration.reference_source; never a team."""',
        "",
    ]
    for node in tree.body:
        segment = ast.get_source_segment(text, node)
        assert segment is not None
        if isinstance(node, ast.ImportFrom) and node.module == "crypto_trade.tournament.v9.sdk":
            parts.append(segment.replace("crypto_trade.tournament.v9.sdk", "t9sdk", 1))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            parts.append(segment)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in keep:
            parts.extend(["", "", segment])
    cls = book.__name__
    parts.extend(["", "", f"def build_strategy() -> {cls}:", f"    return {cls}()"])
    return ("\n".join(parts) + "\n").encode("utf-8")


def calibration_books() -> tuple[str, ...]:
    """The references, then the probes, in the order the run evaluates them."""

    return (*references.REFERENCES, *references.PROBES)


# --------------------------------------------------------------------------------------------------
# the fixture family


@dataclasses.dataclass(frozen=True)
class Term:
    feature: str
    hours: int
    weight: float

    def __post_init__(self) -> None:
        if self.feature not in FEATURES:
            raise ValueError(f"unknown feature {self.feature!r}")
        if self.hours not in LOOKBACKS:
            raise ValueError(f"lookback {self.hours!r} is not one of {LOOKBACKS}")
        if not (math.isfinite(self.weight) and self.weight != 0.0):
            raise ValueError(f"a term's weight is a finite non-zero number, got {self.weight!r}")


@dataclasses.dataclass(frozen=True)
class RankRule:
    """One fixture strategy: a composite of cross-sectional z-scores, then a book."""

    index: int
    terms: tuple[Term, ...]
    side: str
    names: int
    stop: float
    weighting: str

    def __post_init__(self) -> None:
        if not 1 <= len(self.terms) <= MAX_TERMS:
            raise ValueError(f"a rule has 1 to {MAX_TERMS} terms, got {len(self.terms)}")
        if self.side not in SIDES:
            raise ValueError(f"unknown side {self.side!r}")
        if self.weighting not in WEIGHTINGS:
            raise ValueError(f"unknown weighting {self.weighting!r}")
        if self.stop not in STOPS:
            raise ValueError(f"stop {self.stop!r} is not one of {STOPS}")
        limits = POLICY.limits
        if not limits.min_positions <= self.names <= limits.max_positions:
            raise ValueError(f"a book of {self.names} names breaks the limits")

    @property
    def name(self) -> str:
        return f"fixture-{self.index:02d}"

    def key(self) -> tuple[object, ...]:
        return (self.terms, self.side, self.names, self.stop, self.weighting)

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "index": self.index,
            "terms": [dataclasses.asdict(term) for term in self.terms],
            "side": self.side,
            "names": self.names,
            "stop": self.stop,
            "weighting": self.weighting,
        }


def _draw(rng: np.random.Generator, index: int) -> RankRule:
    count = int(rng.integers(1, MAX_TERMS, endpoint=True))
    features = rng.choice(len(FEATURES), size=count, replace=False)
    terms = []
    for feature in features:
        hours = LOOKBACKS[int(rng.integers(len(LOOKBACKS)))]
        size = float(rng.uniform(0.5, 1.5))
        sign = 1.0 if rng.random() < 0.5 else -1.0
        terms.append(Term(FEATURES[int(feature)], hours, round(sign * size, 6)))
    side = SIDES[int(rng.integers(len(SIDES)))]
    limits = POLICY.limits
    names = int(rng.integers(limits.min_positions, limits.max_positions, endpoint=True))
    stop = STOPS[int(rng.integers(len(STOPS)))]
    weighting = WEIGHTINGS[int(rng.integers(len(WEIGHTINGS)))]
    return RankRule(index, tuple(terms), side, names, stop, weighting)


def fixture_rules(count: int, seed: int) -> tuple[RankRule, ...]:
    """``count`` distinct rank rules, rule ``i`` from ``SeedSequence([seed, i])`` (again with an
    attempt counter appended while it equals an earlier rule)."""

    if count < 2:
        raise ValueError(f"a null needs at least two fixtures, got {count}")
    rules: list[RankRule] = []
    seen: set[tuple[object, ...]] = set()
    for index in range(count):
        attempt = 0
        while True:
            entropy = [seed, index] if attempt == 0 else [seed, index, attempt]
            rule = _draw(np.random.default_rng(np.random.SeedSequence(entropy)), index)
            if rule.key() not in seen:
                break
            attempt += 1
        seen.add(rule.key())
        rules.append(rule)
    return tuple(rules)


FIXTURE_TEMPLATE = '''"""Top-40 V9 calibration fixture {name}: a seeded random rank rule, one of the
organizer's near-duplicate null strategies (never a team). Generated by
calibration.fixture_source."""

from __future__ import annotations

import numpy as np
import pandas as pd

from t9sdk import make_valid, xs_zscore


def _finite(values, symbols):
    series = pd.Series(values, dtype=float).reindex(symbols)
    return series.replace([np.inf, -np.inf], np.nan)


def momentum(ctx, hours, symbols):
    close = ctx.bars("close", hours=hours + 1, symbols=symbols)
    return np.log(close.ffill().iloc[-1] / close.bfill().iloc[0])


def volatility(ctx, hours, symbols):
    close = ctx.bars("close", hours=hours + 1, symbols=symbols)
    return np.log(close).diff().std()


def liquidity(ctx, hours, symbols):
    quote = ctx.bars("quote_volume", hours=hours, symbols=symbols)
    return np.log1p(quote.mean())


def volume_trend(ctx, hours, symbols):
    quote = ctx.bars("quote_volume", hours=hours, symbols=symbols)
    recent = quote.iloc[-max(1, hours // 4) :].mean()
    return np.log1p(recent) - np.log1p(quote.mean())


def taker_flow(ctx, hours, symbols):
    buy = ctx.bars("taker_buy_quote_volume", hours=hours, symbols=symbols).sum()
    quote = ctx.bars("quote_volume", hours=hours, symbols=symbols).sum()
    return buy / quote.where(quote > 0)


def range_position(ctx, hours, symbols):
    high = ctx.bars("high", hours=hours, symbols=symbols).max()
    low = ctx.bars("low", hours=hours, symbols=symbols).min()
    close = ctx.bars("close", hours=hours, symbols=symbols).ffill().iloc[-1]
    span = high - low
    return (close - low) / span.where(span > 0)


def funding(ctx, hours, symbols):
    events = ctx.funding(days=max(1, hours // 24), symbols=symbols)
    return events.groupby("symbol", sort=False)["rate"].mean()


def oi_change(ctx, hours, symbols):
    value = ctx.open_interest("oi_value", hours=hours + 1, symbols=symbols)
    return np.log(value.ffill().iloc[-1] / value.bfill().iloc[0])


def btc_beta(ctx, hours, symbols):
    returns = np.log(ctx.bars("close", hours=hours + 1, symbols=symbols)).diff()
    market = np.log(ctx.benchmark("BTC", "close", hours=hours + 1)).diff()
    spread = market.var()
    if not spread > 0:
        return pd.Series(np.nan, index=symbols)
    return returns.apply(lambda column: column.cov(market)) / spread


def size(ctx, hours, symbols):
    ranks = {{member.symbol: member.rank for member in ctx.universe}}
    return pd.Series({{symbol: -float(ranks[symbol]) for symbol in symbols}})


TERMS = {terms}
SIDE = {side!r}
NAMES = {names!r}
STOP = {stop!r}
WEIGHTING = {weighting!r}


class RankRule:
    def decide(self, ctx):
        symbols = [member.symbol for member in ctx.universe]
        composite = pd.Series(0.0, index=symbols)
        for feature, hours, weight in TERMS:
            score = xs_zscore(_finite(feature(ctx, hours, symbols), symbols))
            composite = composite + weight * score.fillna(0.0)
        if SIDE == "long":
            composite = composite.rank(method="first")
        elif SIDE == "short":
            composite = -(-composite).rank(method="first")
        return make_valid(
            composite, ctx.universe, n=NAMES, stops=STOP, limits=ctx.limits, weighting=WEIGHTING
        )


def build_strategy():
    return RankRule()
'''


def fixture_source(rule: RankRule) -> bytes:
    """The strategy file of one fixture rule."""

    terms = "(" + "".join(f"({t.feature}, {t.hours}, {t.weight!r}), " for t in rule.terms) + ")"
    text = FIXTURE_TEMPLATE.format(
        name=rule.name,
        terms=terms,
        side=rule.side,
        names=rule.names,
        stop=rule.stop,
        weighting=rule.weighting,
    )
    return text.encode("utf-8")


# --------------------------------------------------------------------------------------------------
# the null and the thresholds


def _numbers(values: Iterable[object]) -> np.ndarray:
    """The defined values of a ``pairwise`` column (floats or ``None``) as floats."""

    series = pd.to_numeric(pd.Series(list(values), dtype=object), errors="raise")
    return series.dropna().to_numpy(dtype=float)


def distribution(values: Iterable[object], percentile: float) -> dict[str, object]:
    """Percentiles (numpy's linear interpolation) of the defined values, and how many were
    undefined."""

    raw = list(values)
    numbers = _numbers(raw)
    if numbers.size == 0:
        raise ValueError("no defined value: a null needs pairs with a number")
    points = {"p50": 50.0, "p90": 90.0, "p95": 95.0, "p99": 99.0}
    out: dict[str, object] = {
        "pairs": len(raw),
        "defined": int(numbers.size),
        "undefined": len(raw) - int(numbers.size),
        "min": float(numbers.min()),
        "mean": float(numbers.mean()),
        "max": float(numbers.max()),
        **{key: float(np.percentile(numbers, q)) for key, q in points.items()},
        "percentile": float(percentile),
        "at_percentile": float(np.percentile(numbers, percentile)),
    }
    return out


def round_up(value: float, decimals: int) -> float:
    """``value`` rounded up to ``decimals`` places (never below it)."""

    scale = 10**decimals
    rounded = math.ceil(round(value * scale, 9)) / scale
    return float(round(rounded, decimals))


def calibrated_thresholds(
    cosine: Mapping[str, object], rho: Mapping[str, object], sim: Similarity
) -> dict[str, dict[str, float]]:
    """Each threshold: its spec value, the null's percentile, the percentile rounded up, and the
    threshold in force, ``max(spec, rounded)``."""

    out = {}
    for name, spec, stats in (
        ("cosine_threshold", sim.cosine_spec, cosine),
        ("residual_correlation_threshold", sim.residual_correlation_spec, rho),
    ):
        raw = float(stats["at_percentile"])  # type: ignore[arg-type]
        rounded = round_up(raw, sim.threshold_decimals)
        out[name] = {
            "spec": float(spec),
            "null_percentile": raw,
            "null_percentile_rounded_up": rounded,
            "calibrated": float(max(spec, rounded)),
        }
    return out


def flag_counts(
    rows: Sequence[Mapping[str, object]], sims: Mapping[str, Similarity]
) -> dict[str, int]:
    """How many of ``rows`` (pairs with ``cosine`` and ``rho``) each rule flags."""

    from crypto_trade.tournament.v9.similarity import near_duplicate

    return {
        label: sum(1 for row in rows if near_duplicate(row["cosine"], row["rho"], sim))
        for label, sim in sims.items()
    }


# --------------------------------------------------------------------------------------------------
# the receipt


def receipt_bytes(body: Mapping[str, object]) -> bytes:
    """The receipt's bytes: key-sorted, ASCII, strict JSON (indented for review), one final
    newline. Its sha256 is what the policy names."""

    text = json.dumps(body, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False)
    return (text + "\n").encode("ascii")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def data_digest(manifest: Mapping[str, object]) -> str:
    """A frozen directory's data identity, independent of the policy it was built under: the
    sha256 of the canonical JSON of its shape, window and every file's manifest entry. Two mounts
    rebuilt from the same inputs under different policies have different ids and one digest."""

    body = {key: manifest[key] for key in ("kind", "start", "end", "cut", "shape", "files")}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return sha256_bytes(text.encode("ascii"))


def load_receipt(path: Path = RECEIPT_PATH, *, expected_sha256: str | None = None) -> dict:
    """The receipt at ``path``, refused (``CalibrationError``) when it is missing, not strict JSON
    of the schema, not canonical, or -- with ``expected_sha256`` (by default the policy's) -- not
    the receipt the policy names."""

    expected = POLICY.similarity.calibration_receipt if expected_sha256 is None else expected_sha256
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as error:
        raise CalibrationError(f"the calibration receipt {path} cannot be read: {error}") from None
    digest = sha256_bytes(data)
    if expected and digest != expected:
        raise CalibrationError(
            f"{path} hashes to {digest[:12]}…, not the receipt {expected[:12]}… the policy names"
        )

    def refuse(name: str) -> None:
        raise CalibrationError(f"{path} holds {name}: not strict JSON")

    try:
        body = json.loads(data.decode("ascii"), parse_constant=refuse)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CalibrationError(f"{path} is not a JSON receipt: {error}") from None
    if not isinstance(body, dict) or body.get("schema") != RECEIPT_SCHEMA:
        raise CalibrationError(f"{path} is not a {RECEIPT_SCHEMA} receipt")
    if receipt_bytes(body) != data:
        raise CalibrationError(f"{path} is not in the receipt's canonical form")
    return body


def receipt_problems(receipt: Mapping[str, Any], policy: Policy = POLICY) -> list[str]:
    """What keeps ``receipt`` from being the calibration of ``policy``: an empty list when the
    policy's thresholds are the receipt's, its spec values and null parameters are the ones the
    receipt ran under, and the receipt ran the policy's full design (every reference and probe
    with full integrity, ``null_fixtures`` fixtures, no override)."""

    sim = policy.similarity
    problems = []
    run = receipt.get("run", {})
    if run.get("overrides"):
        problems.append(f"the receipt ran with test overrides {run['overrides']}")
    null = receipt.get("null", {})
    if null.get("fixtures") != sim.null_fixtures:
        problems.append(f"the null has {null.get('fixtures')} fixtures, not {sim.null_fixtures}")
    if null.get("seed") != sim.null_seed:
        problems.append(f"the null's seed is {null.get('seed')}, not {sim.null_seed}")
    if null.get("percentile") != sim.null_percentile:
        problems.append(f"the null's percentile is {null.get('percentile')}")
    books = {row.get("name"): row for row in receipt.get("books", [])}
    for name in calibration_books():
        row = books.get(name)
        if row is None:
            problems.append(f"{name} was not evaluated")
        elif row.get("integrity_mode") != "full":
            problems.append(f"{name} ran with {row.get('integrity_mode')} integrity")
    thresholds = receipt.get("thresholds", {})
    for name, spec in (
        ("cosine_threshold", sim.cosine_spec),
        ("residual_correlation_threshold", sim.residual_correlation_spec),
    ):
        entry = thresholds.get(name, {})
        if entry.get("spec") != spec:
            problems.append(f"{name}: the receipt's spec value {entry.get('spec')} is not {spec}")
        if entry.get("calibrated") != getattr(sim, name):
            problems.append(
                f"{name}: the policy holds {getattr(sim, name)}, the receipt calibrated "
                f"{entry.get('calibrated')}"
            )
        raw = entry.get("null_percentile")
        stats = null.get("cosine" if name == "cosine_threshold" else "rho", {})
        if not isinstance(raw, (int, float)) or raw != stats.get("at_percentile"):
            problems.append(f"{name}: the receipt's percentile is not its null's")
        elif entry.get("null_percentile_rounded_up") != round_up(raw, sim.threshold_decimals):
            problems.append(
                f"{name}: the percentile is not rounded up to {sim.threshold_decimals} decimals"
            )
        elif entry.get("calibrated") != max(spec, entry["null_percentile_rounded_up"]):
            problems.append(f"{name}: the threshold is not max(spec, percentile)")
    if receipt.get("residual_reference") != sim.residual_reference:
        problems.append(f"the residual reference was {receipt.get('residual_reference')}")
    return problems


# --------------------------------------------------------------------------------------------------
# the receipt against the evaluator in force (fix round 1, I2)


def _plain(value: object) -> object:
    """``value`` as the receipt holds it: strict JSON, round-tripped."""

    from crypto_trade.tournament.v9.simulation import strict_json

    return json.loads(json.dumps(strict_json(value), allow_nan=False))


def reproduce(mount: Path, receipt: Mapping[str, Any], policy: Policy = POLICY) -> list[str]:
    """What the evaluator in force no longer reproduces of ``receipt`` on ``mount`` (empty: all of
    it). The mount must hold the receipt's data (its data digest). Each reference and probe runs
    in process (``rank.reference_rows``: ``books.run_in_process``, the policy's limits and run
    seed) over the IS Mondays and is scored as the official run scored it
    (``simulation.evaluate_stream``, the DSR at the receipt's trial count, ``scoring.score`` with
    its integrity verdict): its stream sha, its score and its kept 1x and 2x summaries must equal
    the receipt's; ``rank.reference_rows`` must give the receipt's in-process rows; and every
    probe-against-reference pair REFERENCES.md publishes (S, rho and both flags) is derived again
    from those books and returns (:func:`probe_pair_problems`; Task 37 re-review N2)."""

    from crypto_trade.tournament.v9 import metrics, rank
    from crypto_trade.tournament.v9.scoring import score
    from crypto_trade.tournament.v9.simulation import evaluate_stream
    from crypto_trade.tournament.v9.store import CausalStore
    from crypto_trade.tournament.v9.windows import Stage

    store = CausalStore.open(Path(mount))
    if data_digest(store.manifest) != receipt["mount"]["data_digest"]:
        return [f"{mount} does not hold the data the receipt's runs read"]
    problems = []
    now = rank.reference_rows(Path(mount), policy=policy)
    rows = _plain(list(now.rows))
    if rows != receipt["in_process_check"]["rows"]:
        problems.append("rank.reference_rows no longer gives the receipt's in-process rows")
    kept = {row["name"]: row for row in receipt["books"]}
    fold, ranked = policy.scoring.fold_cost_multiplier, policy.scoring.rank_cost_multiplier
    for name in calibration_books():
        row = kept[name]
        stream = now.books[name][0]  # run in process by rank.reference_rows, as a round runs it
        if stream.sha256() != row["stream_sha"]:
            problems.append(f"{name}: the books differ from the receipt's")
            continue
        results, summaries = evaluate_stream(stream, store, stage=Stage.IS)
        s1, s2 = dict(summaries[fold]), dict(summaries[ranked])
        s1["dsr"] = metrics.deflated_sharpe(
            results[fold].daily_returns,
            trial_count=receipt["run"]["trial_count"],
            trial_sharpe_dispersion=policy.scoring.dsr_trial_dispersion,
        )
        tier = score(
            name,
            row["candidate_sha"],
            s1,
            s2,
            stage=Stage.IS,
            integrity_ok=row["integrity_passed"],
            ruined=bool(results[fold].final_state.ruined or results[ranked].final_state.ruined),
        )
        if _plain(tier.as_dict()) != row["score"]:
            problems.append(f"{name}: the score differs from the receipt's")
        if _plain({key: s1.get(key) for key in SUMMARY_1X_KEYS}) != row["summary_1x"]:
            problems.append(f"{name}: the 1x summary differs from the receipt's")
        if _plain({key: s2.get(key) for key in SUMMARY_2X_KEYS}) != row["summary_2x"]:
            problems.append(f"{name}: the 2x summary differs from the receipt's")
    problems += probe_pair_problems(now.books, receipt, policy)
    return problems


def a1_problems(
    mount: Path,
    policy: Policy = POLICY,
    *,
    receipt_path: Path = RECEIPT_PATH,
    expected_sha256: str | None = None,
) -> list[str]:
    """Ruling R-A1-CALIBRATED: why the calibration does not hold for the IS ``mount`` an activation
    binds (empty: it does). The receipt is the one the policy names (:func:`load_receipt`: its
    sha256, ``expected_sha256`` in tests), it calibrated the policy in force
    (:func:`receipt_problems`), its runs read exactly this mount's data (the data digest of the
    mount's manifest -- the data, whatever policy the mount was rebuilt under; the generation is
    bound to the mount by the activation itself), and the evaluator in force still gives every
    number it publishes there (:func:`reproduce`)."""

    from crypto_trade.tournament.v9.store import CausalStore

    sha = policy.similarity.calibration_receipt if expected_sha256 is None else expected_sha256
    if not sha:
        return ["the policy names no calibration receipt: calibrate before A1"]
    try:
        receipt = load_receipt(receipt_path, expected_sha256=sha)
    except CalibrationError as error:
        return [str(error)]
    if expected_sha256 is None:
        found = receipt_problems(receipt, policy)
        if found:
            return [f"the receipt is not the policy's calibration: {'; '.join(found)}"]
    try:
        digest = data_digest(CausalStore.open(Path(mount), verify=False).manifest)
    except (OSError, ValueError, KeyError) as error:
        return [f"the IS mount {mount} cannot be read: {error}"]
    read = str(receipt["mount"]["data_digest"])
    if digest != read:
        return [
            f"the calibration receipt {sha[:12]} read the data {read[:12]}, but the IS mount "
            f"{mount} holds {digest[:12]}: calibrate on this data (scripts/top40v9_calibrate.py) "
            "and name its receipt in the policy"
        ]
    return [
        f"the evaluator in force does not reproduce it: {p}"
        for p in reproduce(mount, receipt, policy)
    ]


# The largest difference between a similarity derived again and the one the receipt holds that
# still reproduces it: numerical (summation order, the last bit of a parsed daily return), never a
# policy number. A change in the similarity or uniqueness math moves a number by far more.
PAIR_TOLERANCE = 1e-9


def probe_pair_problems(
    books: Mapping[str, tuple[Any, pd.Series]], receipt: Mapping[str, Any], policy: Policy = POLICY
) -> list[str]:
    """Task 37 re-review N2: each probe-against-reference pair the receipt holds (and REFERENCES.md
    publishes), derived again from the in-process ``books`` (name -> book stream and 1x daily
    returns, ``rank.reference_rows``' ``books``) exactly as the calibration compared them -- the
    holdings cosine S, the residual correlation rho net of the receipt's residual reference --
    must equal the receipt's within :data:`PAIR_TOLERANCE` (``None`` where it was undefined), and
    the spec and calibrated rules must flag it as the receipt says. The null's 780 fixture pairs
    are not derived again here: their 40 official runs are not re-run (they feed the thresholds,
    which ``receipt_problems`` checks against the receipt's own pairs)."""

    from crypto_trade.tournament.v9 import similarity

    sim = policy.similarity
    spec = dataclasses.replace(
        sim,
        cosine_threshold=sim.cosine_spec,
        residual_correlation_threshold=sim.residual_correlation_spec,
    )
    published = {(row["probe"], row["reference"]): row for row in receipt.get("probes", [])}
    residual = books[receipt["residual_reference"]][1]
    problems = []
    for probe, references_of in PROBE_REFERENCES.items():
        for reference in references_of:
            row = published.get((probe, reference))
            if row is None:
                problems.append(f"{probe} vs {reference}: the receipt publishes no such pair")
                continue
            cosine = similarity.holdings_cosine(books[probe][0].weeks, books[reference][0].weeks)
            rho = similarity.residual_correlation(books[probe][1], books[reference][1], residual)
            for label, value, kept in (("S", cosine, row["cosine"]), ("rho", rho, row["rho"])):
                if (value is None) != (kept is None) or (
                    value is not None and abs(value - kept) > PAIR_TOLERANCE
                ):
                    problems.append(
                        f"{probe} vs {reference}: {label} is {value}, the receipt holds {kept}"
                    )
            for rule, threshold in (("spec", spec), ("calibrated", sim)):
                if similarity.near_duplicate(cosine, rho, threshold) != bool(row[rule]):
                    problems.append(
                        f"{probe} vs {reference}: the {rule} rule flags it otherwise than the "
                        "receipt"
                    )
    return problems


# --------------------------------------------------------------------------------------------------
# the report


def _f(value: object, places: int = 3) -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.{places}f}"
    return str(value)


def _pct(value: object) -> str:
    return "–" if value is None else f"{100.0 * float(value):.1f}%"  # type: ignore[arg-type]


def _cost_line(label: str, cost: Mapping[str, Any]) -> str:
    median = cost.get("median_seconds_per_decision")
    decisions = cost.get("decisions_per_team")
    field = cost.get("projected_field_seconds")
    return (
        f"| {label} | {len(cost.get('seconds_per_decision') or {})} | {_f(median, 4)} | "
        f"{_f(decisions, 0)} | {_f(None if field is None else field / 60.0, 1)} | "
        f"{'**yes**' if cost.get('escalate') else 'no'} |"
    )


def _terms(rule: Mapping[str, Any]) -> str:
    out = ""
    for term in rule["terms"]:
        weight = float(term["weight"])
        lookback = "" if term["feature"] == "size" else f"({term['hours']}h)"
        sign = ("−" if weight < 0 else "+") if out else ("−" if weight < 0 else "")
        out += f"{' ' if out else ''}{sign}{' ' if out else ''}{abs(weight):.2f}·"
        out += f"{term['feature']}{lookback}"
    return out


def render_report(receipt: Mapping[str, Any], digest: str) -> str:
    """``report.md``: the receipt for a reader. Generated from the receipt; never edited."""

    run, mount, null = receipt["run"], receipt["mount"], receipt["null"]
    books = list(receipt["books"])
    named = [row for row in books if row["kind"] != "fixture"]
    fixtures = [row for row in books if row["kind"] == "fixture"]
    lines = [
        "# Top-40 V9 calibration report",
        "",
        "_Generated by `scripts/top40v9_calibrate.py` from `receipt.json` "
        f"(sha256 `{digest}`). Do not edit._",
        "",
        f"- IS mount `is-{mount['id']}` (cut {mount['cut']}, shape {mount['shape']}), data digest "
        f"`{mount['data_digest']}`.",
        f"- Policy at calibration `{run['policy_sha256']}`; code `{run['commit']}`"
        + (f" with uncommitted changes {run['dirty']}" if run["dirty"] else "")
        + "; test overrides: "
        + (", ".join(run["overrides"]) if run["overrides"] else "none")
        + ".",
        f"- Every strategy ran through `official.official_evaluate` on IS, integrity "
        f"`{run['integrity_mode']}`, CPUs {run['cpus']}, DSR trial count {run['trial_count']}.",
        "",
        "## Cost of an official evaluation (R-INTEGRITY-COST-SCHEDULE)",
        "",
        "| Runs | n | median s/decision | decisions per run | projected field (min) | over the "
        "limit |",
        "|---|---|---|---|---|---|",
        _cost_line("references and probes", receipt["cost"]["references_and_probes"]),
        _cost_line("fixtures", receipt["cost"]["fixtures"]),
        _cost_line("all", receipt["cost"]["all"]),
        "",
        f"The projection is the median seconds per decision × the median decisions per run × "
        f"{receipt['cost']['all']['field_teams']} teams, run serially; the limit is "
        f"{receipt['cost']['all']['threshold_seconds']} s per decision (median). "
        + run["started_note"]
        + ". These are organizer strategies -- the references read no market data, each fixture "
        f"at most {MAX_TERMS} features over at most {max(LOOKBACKS) + 1} hours -- so this is a "
        "floor: a team's strategy can cost far more per decision. Each round's own `cost.json` "
        "(`evaluate.evaluate_round`) is the binding measurement, and it raises a median above the "
        "limit with the user at C1 by itself.",
        "",
        "## References and probes on IS",
        "",
        "| Book | Tier | 2× Sharpe | worst fold 2× | 2× max DD | + folds | 1× Sharpe | 1× CAGR | "
        "integrity | s | decisions |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in named:
        score = row["score"] or {}
        failed = ", ".join(row["integrity_failed"])
        verdict = "passed" if row["integrity_passed"] else f"FAILED {failed}"
        lines.append(
            f"| `{row['name']}` ({row['kind']}) | {score.get('tier', '–')} | "
            f"{_f(score.get('sharpe_rank'))} | {_f(score.get('worst_fold_rank'))} | "
            f"{_pct(score.get('max_dd_rank'))} | {_f(score.get('positive_folds'))} | "
            f"{_f(score.get('sharpe_1x'))} | {_pct(score.get('cagr_1x'))} | "
            f"{verdict} | {_f(row['seconds'], 1)} | {row['decisions']} |"
        )
    btc = receipt.get("btc")
    if btc:
        lines += [
            "",
            f"BTC buy and hold (the tearsheet benchmark, no costs, no tier): 1× Sharpe "
            f"{_f(btc.get('sharpe_1x'))}, CAGR {_pct(btc.get('cagr_1x'))}, max drawdown "
            f"{_pct(btc.get('max_dd_1x'))}.",
        ]
    lines += ["", "## Expected tiers (spec §9; recorded, never tuned)", ""]
    for name, entry in receipt["tiers"].items():
        verdict = "as expected" if entry["observed"] == entry["expected"] else "**NOT as expected**"
        lines.append(
            f"- `{name}`: tier {entry['observed']}, expected {entry['expected']} — {verdict}."
        )
    lines += [
        "",
        "## Probes against their references (spec §6)",
        "",
        "| Probe | Reference | S | ρ | flagged (spec) | flagged (calibrated) |",
        "|---|---|---|---|---|---|",
    ]
    for row in receipt["probes"]:
        lines.append(
            f"| `{row['probe']}` | `{row['reference']}` | {_f(row['cosine'], 4)} | "
            f"{_f(row['rho'], 4)} | {_f(row['spec'] > 0)} | {_f(row['calibrated'] > 0)} |"
        )
    cosine, rho = null["cosine"], null["rho"]
    lines += [
        "",
        "## The near-duplicate null (spec §8.3)",
        "",
        f"{null['fixtures']} seeded random rank rules (seed {null['seed']}), {null['pairs']} "
        f"pairs, compared as a round compares teams (`uniqueness.pairs`, residual reference "
        f"`{receipt['residual_reference']}` at 1×).",
        "",
        "| Statistic | defined | min | p50 | p90 | p95 | p99 | max |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for label, stats in (("cosine S", cosine), ("residual ρ", rho)):
        lines.append(
            f"| {label} | {stats['defined']}/{stats['pairs']} | {_f(stats['min'], 4)} | "
            f"{_f(stats['p50'], 4)} | {_f(stats['p90'], 4)} | {_f(stats['p95'], 4)} | "
            f"{_f(stats['p99'], 4)} | {_f(stats['max'], 4)} |"
        )
    lines += [
        "",
        "| Threshold | spec | null percentile | rounded up | in force |",
        "|---|---|---|---|---|",
    ]
    for name, entry in receipt["thresholds"].items():
        lines.append(
            f"| `{name}` | {_f(entry['spec'], 3)} | {_f(entry['null_percentile'], 6)} | "
            f"{_f(entry['null_percentile_rounded_up'], 3)} | **{_f(entry['calibrated'], 3)}** |"
        )
    lines += [
        "",
        f"Null pairs flagged as near-duplicates: {null['flagged']['spec']} under the spec "
        f"thresholds, {null['flagged']['calibrated']} under the calibrated ones.",
        "",
        "## The fixtures",
        "",
        "| Fixture | rule | side | names | stop | weights | tier | 2× Sharpe | s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in fixtures:
        rule, score = row["rule"], row["score"] or {}
        lines.append(
            f"| `{row['name']}` | {_terms(rule)} | {rule['side']} | {rule['names']} | "
            f"{rule['stop']} | {rule['weighting']} | {score.get('tier', '–')} | "
            f"{_f(score.get('sharpe_rank'))} | {_f(row['seconds'], 1)} |"
        )
    return "\n".join(lines) + "\n"


__all__ = [
    "a1_problems",
    "CALIBRATION_RELATIVE",
    "EXPECTED_TIERS",
    "FEATURES",
    "LOOKBACKS",
    "PROBE_REFERENCES",
    "RECEIPT_NAME",
    "RECEIPT_PATH",
    "RECEIPT_SCHEMA",
    "REPORT_NAME",
    "STOPS",
    "SUMMARY_1X_KEYS",
    "SUMMARY_2X_KEYS",
    "CalibrationError",
    "RankRule",
    "Term",
    "calibrated_thresholds",
    "calibration_books",
    "data_digest",
    "distribution",
    "fixture_rules",
    "fixture_source",
    "flag_counts",
    "PAIR_TOLERANCE",
    "probe_pair_problems",
    "load_receipt",
    "receipt_bytes",
    "receipt_problems",
    "reference_source",
    "render_report",
    "reproduce",
    "round_up",
    "sha256_bytes",
]
