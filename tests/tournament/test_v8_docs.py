"""Task 23: the generated documents (``python -m crypto_trade.tournament.v8.docs``).

The team kit's five documents -- RULES, API, DATA, TAXONOMY, PLAYBOOK -- and the charter at the
repository root are rendered from ``POLICY`` and from the code they describe: the SDK's signatures
and docstrings, the kit's argparse, the source review's and the invariance suite's constants, and,
for DATA, the IS mount's manifest and arrays. ``--check`` re-renders and compares bytes, so a doc
that drifts from the policy, the code or the mount fails it.

DATA is rendered from whichever mount it is given and names that mount's id; the committed DATA is
the provisional IS mount's, which lives under the gitignored ``data/``, so the test that re-renders
it skips where the mount is absent. Every other test runs on the fixture mount.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import inspect
import io
import re
import shutil
from pathlib import Path

import pytest
from tests.tournament.v8_fixtures import make_fixture_mount, make_fixture_store

from crypto_trade.tournament.v8 import (
    broker,
    calibration,
    docs,
    invariance,
    jail,
    kit,
    kit_build,
    kit_eda,
    regimes,
    sdk,
    source_review,
    thesis,
)
from crypto_trade.tournament.v8.books import load_strategy, run_in_process
from crypto_trade.tournament.v8.funding import SOURCES as FUNDING_SOURCES
from crypto_trade.tournament.v8.integrity import asset_names
from crypto_trade.tournament.v8.policy import POLICY, policy_sha256
from crypto_trade.tournament.v8.sdk.validate import VIOLATION_CODES
from crypto_trade.tournament.v8.windows import Stage, stage_bounds, stage_mondays

ROOT = Path(__file__).resolve().parents[2]
DOCS_DIR = ROOT / docs.DOCS_RELATIVE
CHARTER = ROOT / docs.CHARTER_NAME
IS_START, IS_END = stage_bounds(Stage.IS)
HIDDEN_FLAGS = ("--data", "--clock", "--lane")


def committed(name: str) -> str:
    return (DOCS_DIR / name).read_text(encoding="utf-8")


def run_docs(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = docs.main(list(argv))
    return code, out.getvalue()


def real_mount() -> Path | None:
    """The mount the committed DATA names, when this checkout has it."""

    mount_id = docs.data_mount_id(committed("DATA.md"))
    if mount_id is None:
        return None
    path = ROOT / docs.MOUNTS_RELATIVE / f"is-{mount_id}"
    return path if path.is_dir() else None


def patched(**changes) -> object:
    """``POLICY`` with one section's fields replaced: ``patched(costs={"fee_bps": 6.0})``."""

    ((section, fields),) = changes.items()
    return dataclasses.replace(
        POLICY, **{section: dataclasses.replace(getattr(POLICY, section), **fields)}
    )


@pytest.fixture(scope="module")
def fixture_mount(tmp_path_factory) -> Path:
    generation = make_fixture_store(
        tmp_path_factory.mktemp("docs-data"), weeks=331, start="2020-01-06"
    )
    return make_fixture_mount(generation, IS_END)


# --------------------------------------------------------------------------------------------------
# what is generated, and where


def test_the_team_docs_are_the_ones_the_kit_ships() -> None:
    assert docs.TEAM_DOCS == kit_build.DOC_NAMES
    assert ROOT / docs.DOCS_RELATIVE == kit_build.DEFAULT_DOCS
    for name in docs.TEAM_DOCS:
        assert (DOCS_DIR / name).is_file(), name
    assert CHARTER.is_file()


def test_the_kit_materialises_with_the_generated_docs(tmp_path) -> None:
    manifest = kit_build.materialise(tmp_path / "kit", allow_dirty=True)
    for name in docs.TEAM_DOCS:
        shipped = (tmp_path / "kit" / "docs" / name).read_bytes()
        assert shipped == (DOCS_DIR / name).read_bytes(), name
        assert f"docs/{name}" in manifest.files
    assert "crypto_trade.tournament.v8.docs" not in manifest.modules  # organizer-only


def test_rendering_is_deterministic(fixture_mount) -> None:
    assert docs.render(fixture_mount) == docs.render(fixture_mount)
    assert set(docs.render(None)) == set(docs.render(fixture_mount)) - {docs.data_path()}


def test_docs_export_uses_this_checkouts_code_even_if_the_destination_has_sources(
    tmp_path, fixture_mount
):
    alternate = tmp_path / "src/crypto_trade/tournament/v8/policy.py"
    alternate.parent.mkdir(parents=True)
    alternate.write_text("raise RuntimeError('destination source must never execute')\n")
    expected = docs.render(fixture_mount)
    code, out = run_docs("--write", "--root", str(tmp_path), "--mount", str(fixture_mount))
    assert code == 0, out
    for relative, body in expected.items():
        assert (tmp_path / relative).read_text() == body
    assert alternate.read_text().startswith("raise RuntimeError")


# --------------------------------------------------------------------------------------------------
# --check


def test_check_passes_on_the_committed_documents() -> None:
    code, out = run_docs("--check", "--skip-data")
    assert code == 0, out


def test_check_passes_on_the_committed_data_doc() -> None:
    if real_mount() is None:
        pytest.skip("the IS mount the committed DATA.md names is not in this checkout (data/)")
    code, out = run_docs("--check")
    assert code == 0, out


POLICY_CHANGES = [
    ({"costs": {"fee_bps": 6.0}}, ("RULES.md", docs.CHARTER_NAME)),
    ({"costs": {"participation": 0.002}}, ("RULES.md",)),
    ({"limits": {"max_abs_weight": 0.25}}, ("RULES.md", docs.CHARTER_NAME)),
    ({"limits": {"min_stop": 0.03}}, ("RULES.md",)),
    ({"budget": {"research_hours_per_round": 5.0}}, ("RULES.md", "PLAYBOOK.md")),
    ({"budget": {"concurrency": POLICY.budget.concurrency + 1}}, ("RULES.md", docs.CHARTER_NAME)),
    ({"runtime": {"max_lookback_hours": 8760}}, ("RULES.md",)),
    ({"runtime": {"max_memory_mb": 4096}}, ("RULES.md",)),
    ({"scoring": {"is_min_positive_folds": 3}}, ("RULES.md", docs.CHARTER_NAME)),
    ({"invariance": {"calendar_shift_days": (7, 371)}}, ("RULES.md",)),
    ({"official": {"secret_start_max_weeks": 60}}, ("RULES.md",)),
    ({"lifecycle": {"delisting_latency_minutes": 6}}, ("RULES.md",)),
    # A bound receipt refuses a mismatched threshold before document drift is compared.
    (
        {"similarity": {"cosine_threshold": 0.7}},
        ("REFERENCES.md", "cosine_threshold")
        if POLICY.similarity.calibration_receipt
        else ("RULES.md",),
    ),
    ({"taxonomy": {"max_teams_per_family": 3}}, ("TAXONOMY.md",)),
    (
        {
            "taxonomy": {
                "families": tuple(
                    (fid, "mean reversion" if fid == "F03" else label)
                    for fid, label in POLICY.taxonomy.families
                )
            }
        },
        ("TAXONOMY.md",),
    ),
]


@pytest.mark.parametrize(
    ("change", "drifted"), POLICY_CHANGES, ids=[str(change) for change, _ in POLICY_CHANGES]
)
def test_check_fails_after_a_policy_number_changes(monkeypatch, change, drifted) -> None:
    monkeypatch.setattr(docs, "POLICY", patched(**change))
    code, out = run_docs("--check", "--skip-data")
    assert code == 1, out
    for name in drifted:
        assert name in out, (name, out)


def test_the_full_is_sentence_follows_full_is_checks(monkeypatch) -> None:
    """RULES §9 renders its full-IS sentence from ``invariance.FULL_IS_CHECKS``: a different tuple
    is a different sentence, and ``--check`` reports RULES as drifted."""

    is_mondays = len(stage_mondays(Stage.IS))
    full = ", ".join(f"`{check}`" for check in invariance.FULL_IS_CHECKS)
    sentence = f"Full integrity also runs {full} over all {is_mondays} IS Mondays"
    assert sentence in committed("RULES.md")
    monkeypatch.setattr(invariance, "FULL_IS_CHECKS", ("calendar_shift",))
    rendered = docs.render_rules()
    assert f"Full integrity also runs `calendar_shift` over all {is_mondays} IS Mondays" in (
        rendered
    )
    assert sentence not in rendered
    code, out = run_docs("--check", "--skip-data")
    assert code == 1 and "RULES.md" in out, out


def test_check_names_a_hand_edited_or_missing_document(tmp_path, fixture_mount) -> None:
    code, out = run_docs("--write", "--root", str(tmp_path), "--mount", str(fixture_mount))
    assert code == 0, out
    code, out = run_docs("--check", "--root", str(tmp_path), "--mount", str(fixture_mount))
    assert code == 0, out
    rules = tmp_path / docs.DOCS_RELATIVE / "RULES.md"
    rules.write_text(rules.read_text(encoding="utf-8").replace("bps", "bp"), encoding="utf-8")
    (tmp_path / docs.DOCS_RELATIVE / "PLAYBOOK.md").unlink()
    code, out = run_docs("--check", "--root", str(tmp_path), "--mount", str(fixture_mount))
    assert code == 1
    assert "RULES.md" in out and "PLAYBOOK.md" in out
    assert "API.md" not in out


def test_check_finds_the_mount_data_names_by_itself(tmp_path, fixture_mount) -> None:
    mounts = tmp_path / docs.MOUNTS_RELATIVE
    mounts.mkdir(parents=True)
    shutil.copytree(fixture_mount, mounts / fixture_mount.name)
    code, out = run_docs("--write", "--root", str(tmp_path))  # the one mount there
    assert code == 0, out
    code, out = run_docs("--check", "--root", str(tmp_path))
    assert code == 0, out
    data = (tmp_path / docs.DOCS_RELATIVE / "DATA.md").read_text(encoding="utf-8")
    assert docs.data_mount_id(data) == fixture_mount.name.removeprefix("is-")


def test_check_without_the_named_mount_is_an_error_not_a_pass(tmp_path, fixture_mount) -> None:
    code, out = run_docs("--write", "--root", str(tmp_path), "--mount", str(fixture_mount))
    assert code == 0, out
    code, out = run_docs("--check", "--root", str(tmp_path))  # no data/ under this root
    assert code == 1
    assert "mount" in out


def test_the_cli_needs_one_action() -> None:
    with pytest.raises(SystemExit) as stop:
        docs.main([])
    assert stop.value.code == 2


# --------------------------------------------------------------------------------------------------
# RULES


def needles_from_policy_and_code() -> list[str]:
    """What RULES must state, each rendered here from POLICY or the code (the carries)."""

    p = POLICY
    full_runs, full_decisions = kit.integrity_cost("full")
    inv = p.invariance
    return [
        # the book (§4)
        f"{p.limits.min_positions}",
        f"{p.limits.min_abs_weight * 100:g}%",
        f"{p.limits.max_abs_weight * 100:g}%",
        f"{p.limits.min_stop * 100:g}%",
        f"{p.limits.max_stop * 100:g}%",
        *VIOLATION_CODES,
        "P(1−d)",
        "P(1+d)",
        "min(open, S)",
        "max(open, S)",
        # costs
        f"{p.costs.fee_bps:g} bps",
        f"{p.costs.slippage_bps:g} bps",
        f"{p.costs.stop_extra_bps:g} bps",
        f"{p.costs.delisting_extra_bps:g} bps",
        f"{p.costs.participation * 100:g}%",
        # windows
        p.windows.warmup_start,
        p.windows.is_start,
        p.windows.holdout_start,
        *p.windows.is_fold_starts,
        "sealed",
        # scoring R10
        f"{p.scoring.is_min_positive_folds} of {len(p.windows.is_fold_starts)}",
        f"{p.scoring.holdout_min_positive_folds} of {len(p.windows.holdout_fold_starts)}",
        "worst-fold",
        "CAGR",
        "tier C",
        "witnessed",
        # runtime
        f"{p.runtime.cpu_seconds_per_decision:g} s",
        f"{p.runtime.wall_seconds_per_decision:g} s",
        f"{p.runtime.max_memory_mb}",
        f"{p.runtime.stderr_cap_bytes:,}",
        f"{p.runtime.max_rows_per_request:,}",
        f"{p.runtime.max_lookback_hours:,}",
        f"{p.runtime.max_lookback_days}",
        f"{p.runtime.max_lookback_weeks}",
        "Landlock",
        # source review
        *sorted(source_review.REFUSAL_KINDS),
        *sorted(source_review.ALLOWED_IMPORT_ROOTS - {"__future__"}),
        *sorted(source_review.PRIVATE_T7SDK_SUBMODULES),
        *sorted(source_review.LIGHTGBM_PUBLIC),
        *sorted(source_review.SAFE_DUNDER_ATTRIBUTES),
        f"{source_review.MAX_NUMERIC_LITERALS}",
        f"{source_review.MAX_DECODED_BYTES}",
        f"{source_review.MAX_SOURCE_CHARS // 1024} KB",
        "from numpy import linalg as la",
        "la = np.linalg",
        "df['open']",
        "'1ME'",
        "attrgetter",
        "itemgetter",
        "import sys",
        "model_to_string",
        "DataFrame.query",
        "ctx.decision_time",
        "decision_index",
        "ctx.rng()",
        "first positional",
        "print()",
        # anti-hindsight
        *invariance.CHECKS,
        *(f"+{days} d" for days in inv.calendar_shift_days),
        f"+{inv.full_shift_days} d",
        f"×{inv.magnitude_factor:g}",
        f"{p.official.secret_start_max_weeks}",
        "twin",
        "July 2026",
        docs.PROHIBITION,
        f"A test on a call count that can change behaviour after call {inv.window_mondays}",
        f"period n ≤ {inv.window_mondays}",
        "is prohibited",
        "does not guarantee to detect",
        "nested containers count together",
        "seeded deterministically",
        "advised",
        f"`{jail.JAIL_KIT}`",
        f"`{jail.JAIL_DATA}`",
        f"`{jail.JAIL_LANE}`",
        f"`PYTHONHASHSEED={broker.worker_env('/')['PYTHONHASHSEED']}`",
        f"`TZ={broker.worker_env('/')['TZ']}`",
        *(f"`{kwarg}`" for kwarg in source_review.ALWAYS_FILE_KWARGS),
        *(f"`{kwarg}`" for kwarg in source_review.STRING_FILE_KWARGS),
        # integrity, budget, rounds
        f"{full_runs} runs",
        f"{full_decisions} decisions",
        f"{p.budget.research_hours_per_round:g} h",
        f"{p.budget.concurrency} teams",
        f"{p.budget.rounds} IS rounds",
        f"+{p.budget.organizer_bug_credit_minutes} min",
        f"{p.budget.kill_grace_seconds} s",
        f"exit code {kit.EXIT_DEADLINE}",
        f"{p.taxonomy.max_teams_per_family} teams",
        f"{p.similarity.cosine_threshold:g}",
        f"{p.similarity.residual_correlation_threshold:g}",
        f"{p.similarity.residual_cosine_floor:g}",
        "anonymous",
        "No web",
    ]


def test_rules_states_every_carry() -> None:
    text = committed("RULES.md")
    missing = [needle for needle in needles_from_policy_and_code() if needle not in text]
    assert missing == []


def test_rules_states_the_prohibition_before_the_backstops() -> None:
    """R-COUNTER-RESIDUAL-WORDING: the residual is a prohibition first; detection and the
    backstops come after it, and nothing reads as a permission."""

    text = committed("RULES.md")
    start = text.index(docs.PROHIBITION)
    prohibited = text.index("is prohibited", start)
    assert prohibited < text.index("does not guarantee to detect", start)
    assert text.index("does not guarantee to detect") < text.index("The backstops are")
    for permission in ("cannot be prevented", "Disclosed residuals", "your own counter"):
        assert permission not in text, permission
    assert "`'ME'`" not in text  # not an IS asset: the example was wrong (M3)


def test_rules_time_states_the_counter_window() -> None:
    """R-COUNTER-WINDOW: behaviour that depends on a count of calls, however stored, is allowed
    only when it is periodic with period n <= the invariance window or settles by that call
    (warm-up, first-call fitting and caching qualify); any count test that can change behaviour
    after that call is prohibited, with rules keyed on decision_time or a data-age anchor -- in
    that order -- and §9 then keeps the detection and backstop sentence."""

    text = committed("RULES.md")
    time = next(line for line in text.splitlines() if line.startswith("- **Time:**"))
    window = POLICY.invariance.window_mondays
    allowed, prohibited = time.index("**allowed**"), time.index("**prohibited**")
    assert allowed < prohibited
    assert "however stored (an int, the length of a stored list)" in time
    assert f"periodic with period n ≤ {window} or settles by call {window}" in time
    assert "warm-up, first-call initialisation or fitting and caching qualify" in time
    assert f"Any other test on a count that can change behaviour after call {window} is" in time
    assert "accumulating in-memory history is fine unless its length is tested" in time
    assert "`decision_time` or on a data-age anchor is prohibited too" in time
    assert "for any N" not in text and "one-way threshold" not in text  # R-COUNTER-CADENCE gone
    assert text.index(time) < text.index("does not guarantee to detect")
    shipped = inspect.getsource(invariance)  # the kit ships it: same rule, no superseded wording
    assert "one-way threshold" not in shipped and "R-COUNTER-CADENCE" not in shipped
    assert "after the invariance window" in shipped


def test_the_counter_window_follows_the_invariance_window(monkeypatch) -> None:
    window = POLICY.invariance.window_mondays
    policy = patched(invariance={"window_mondays": window // 2})
    rendered = docs.render_rules(policy)  # the policy handed in, not the module's
    assert f"period n ≤ {window // 2} or settles by call {window // 2}:" in rendered
    assert f"after call {window // 2} is" in rendered
    assert f"period n ≤ {window} " not in rendered
    monkeypatch.setattr(docs, "POLICY", policy)
    code, out = run_docs("--check", "--skip-data")
    assert code == 1 and "RULES.md" in out, out


def test_rules_trials_prohibit_off_ledger_evaluation() -> None:
    """R-OFF-LEDGER-EVAL: §11 prohibits scoring a candidate outside the kit and touching the
    ledger, and allows EDA."""

    text = committed("RULES.md")
    trials = next(line for line in text.splitlines() if line.startswith("- **Trials:**"))
    prohibited = trials.index("**Prohibited:**")
    for needle in (
        "running a candidate's strategy code, or its `decide()`, over any weeks of the mount "
        "outside the `t8`",
        "scoring a candidate, or books derived from it, with any engine (the kit's included) "
        "outside `t8 eval`",
        "minting a ledger ticket",
        "interfering with the organizer-owned trial service",
    ):
        assert needle in trials[prohibited:], needle
    assert f"EDA with `{kit_build.EDA_NAME}`, signal statistics included, is allowed" in trials


def test_rules_lists_the_warning_minutes_in_order() -> None:
    text = committed("RULES.md")
    assert ", ".join(f"T−{m}" for m in POLICY.budget.warning_minutes) in text


def test_rules_lists_the_invariance_checks_in_suite_order() -> None:
    text = committed("RULES.md")
    assert ", ".join(f"`{check}`" for check in invariance.CHECKS) + "." in text


def test_the_charter_records_one_team_at_a_time() -> None:
    """R-ONE-TEAM-AT-A-TIME: the charter's amendments carry the user's words of 2026-10-13,
    verbatim, and what they decided; R15 keeps the policy's ceiling."""

    text = CHARTER.read_text(encoding="utf-8")
    assert '"ok, we go little by little each team at time. Let me know"' in text
    assert "Every round opens one team at a time (`top40v8_round.py open`" in text
    assert f"R15's {POLICY.budget.concurrency} stays the ceiling" in text


@pytest.mark.parametrize("name", ["RULES.md", docs.CHARTER_NAME])
def test_every_concurrency_mention_is_the_policy(name) -> None:
    """Each statement of how many teams research at a time is the policy's, not just one."""

    path = CHARTER if name == docs.CHARTER_NAME else DOCS_DIR / name
    found = re.findall(r"(\d+) teams research at a time", path.read_text(encoding="utf-8"))
    assert found
    assert set(found) == {str(POLICY.budget.concurrency)}


# --------------------------------------------------------------------------------------------------
# API


def test_api_documents_every_public_sdk_name() -> None:
    text = committed("API.md")
    for name in sdk.__all__:
        assert f"### `{name}`" in text, name
        obj = getattr(sdk, name)
        if inspect.isfunction(obj):
            signature = next(line for line in text.splitlines() if line.startswith(f"{name}("))
            for parameter in inspect.signature(obj).parameters:
                assert parameter in signature, (name, parameter)
        doc = inspect.getdoc(obj) if not isinstance(obj, tuple) else None
        if doc:
            first = " ".join(doc.split("\n\n")[0].split()).replace("``", "`")
            assert first[:60] in " ".join(text.split()), name


def test_api_documents_every_week_context_member() -> None:
    text = committed("API.md")
    for name, member in vars(sdk.WeekContext).items():
        if name.startswith("_") or not (callable(member) or isinstance(member, property)):
            continue
        assert f"ctx.{name}" in text, name


def test_api_book_limits_table_is_the_policy() -> None:
    text = committed("API.md")
    for field in dataclasses.fields(sdk.BookLimits):
        value = getattr(POLICY.limits, field.name)
        assert f"| `{field.name}` | `{field.type}` | `{value!r}` |" in text, field.name


def test_api_example_is_the_one_rendered() -> None:
    text = committed("API.md")
    assert f"```python\n{docs.EXAMPLE_STRATEGY}```" in text


def test_api_example_passes_source_review_and_trades_valid_books(tmp_path, fixture_mount) -> None:
    store = kit_eda.open_mount(fixture_mount)
    names = set(asset_names(store))
    mount = real_mount()
    if mount is not None:
        names |= set(asset_names(kit_eda.open_mount(mount)))
    assert source_review.review(docs.EXAMPLE_STRATEGY, asset_names=frozenset(names)) == []
    path = tmp_path / "strategy.py"
    path.write_text(docs.EXAMPLE_STRATEGY, encoding="utf-8")
    mondays = list(stage_mondays(Stage.IS))[20:24]
    stream = run_in_process(
        load_strategy(path),
        store,
        mondays,
        limits=sdk.BookLimits(),
        run_seed=POLICY.runtime.run_seed,
    )
    assert [week.status for week in stream.weeks] == ["valid"] * len(mondays)


def test_api_lists_the_closed_submodules_rules_points_to() -> None:
    api = committed("API.md")
    for name in source_review.FORBIDDEN_SUBMODULES:
        assert f"`{name}`" in api, name
    assert "API.md lists the closed submodules" in committed("RULES.md")


def test_api_states_the_library_versions() -> None:
    text = committed("API.md")
    for line in docs.environment_lines():
        assert line in text


# --------------------------------------------------------------------------------------------------
# DATA


def test_data_renders_the_mount_it_is_given(fixture_mount) -> None:
    text = docs.render_data(fixture_mount)
    store = kit_eda.open_mount(fixture_mount)
    assert docs.data_mount_id(text) == store.id
    assert f"{len(store.hours):,}" in text
    assert f"{len(store.symbols)} symbols" in text
    membership = store.raw_table("membership")
    assert f"{membership['week'].nunique()} Mondays" in text
    for column in (*sdk.BAR_FIELDS, *sdk.OI_FIELDS, "funding_time", "mark_price", "announced_at"):
        assert f"`{column}`" in text, column
    lag = POLICY.lifecycle.oi_available_lag_minutes
    assert f"h + 1h + {lag} min" in text
    assert "long/short ratios are absent" in text.lower()


def test_data_lists_every_open_interest_start(fixture_mount) -> None:
    """Every symbol's first OI reading is accounted for: on a date the doc lists, or in the group
    whose OI starts with the symbol's own first traded bar, or among those with none."""

    store = kit_eda.open_mount(fixture_mount)
    starts = docs.oi_starts(store)
    text = docs.render_data(fixture_mount)
    assert set(starts) == set(store.symbols)
    for symbol, start in starts.items():
        if start.kind == "date":
            assert start.first.date().isoformat() in text, symbol
    counts = {
        kind: sum(1 for s in starts.values() if s.kind == kind) for kind in ("listing", "none")
    }
    if counts["listing"]:
        assert f"{counts['listing']} symbols" in text or "1 symbol" in text


def test_data_states_the_marks_and_the_asset_names_of_its_mount(fixture_mount) -> None:
    text = docs.render_data(fixture_mount)
    store = kit_eda.open_mount(fixture_mount)
    funding = store.raw_table("funding")
    rest = int((funding["source"] == FUNDING_SOURCES[1]).sum())
    marks = funding["mark_price"].isna()
    assert f"({rest:,} REST rows here)" in text
    assert "the hour's open, or the last traded close when the bar did not trade" in text
    assert f"NaN when neither exists ({int(marks.sum()):,} rows over" in text
    assert f"{funding.loc[marks, 'symbol'].nunique()} symbols here" in text
    line = next(line for line in text.splitlines() if line.startswith("- **Asset names**"))
    listed = line.split(": ", 1)[1].rstrip(".").split(", ")
    assert listed == sorted(asset_names(store))


def test_committed_data_names_its_verified_mount_or_explicitly_remains_pending() -> None:
    text = committed("DATA.md")
    mount = real_mount()
    if docs.data_mount_id(text) is None:
        assert "No V8 IS mount is bound yet" in text
        assert "regenerate this document from that mount before activation" in text
        assert "receipt is accepted as V8 readiness evidence" in text
    elif mount is None:
        pytest.skip("the named V8 IS mount is absent")
    else:
        assert text == docs.render_data(mount)
        assert "## Open interest coverage" in text and "never 0" in text



def test_docs_never_hard_code_a_mount_id() -> None:
    source = Path(docs.__file__).read_text(encoding="utf-8")
    assert re.search(r"[0-9a-f]{64}", source) is None
    assert "1a04ad21" not in source


# --------------------------------------------------------------------------------------------------
# REFERENCES (Task 37)


def test_references_are_the_calibration_receipts_scorecards() -> None:
    sim = POLICY.similarity
    if not sim.calibration_receipt:
        pytest.skip("not calibrated yet")
    receipt = calibration.load_receipt(expected_sha256=sim.calibration_receipt)
    text = committed("REFERENCES.md")
    assert text == docs.render_references()
    assert f"`{sim.calibration_receipt[:12]}`" in text
    rows = {row["name"]: row for row in receipt["books"]}
    for name in calibration.calibration_books():
        score = rows[name]["score"]
        assert f"`{name}`" in text
        assert f"| {score['tier']} | {score['sharpe_rank']:.3f} |" in text, name
    assert f"S ≥ {docs._num(sim.cosine_threshold)}" in text
    assert f"ρ ≥ {docs._num(sim.residual_correlation_threshold)}" in text


def test_references_refuse_a_receipt_the_policy_does_not_name(monkeypatch) -> None:
    if not POLICY.similarity.calibration_receipt:
        pytest.skip("not calibrated yet")
    with pytest.raises(docs.DocsError, match="not the receipt"):
        docs.render_references(patched(similarity={"calibration_receipt": "0" * 64}))
    with pytest.raises(docs.DocsError, match="residual_correlation_threshold"):
        docs.render_references(patched(similarity={"residual_correlation_threshold": 0.99}))
    with pytest.raises(docs.DocsError, match="null"):
        docs.render_references(patched(similarity={"null_fixtures": 39}))


def test_rules_and_references_before_calibration_say_so() -> None:
    uncalibrated = patched(similarity={"calibration_receipt": ""})
    assert "V8 calibration has not run" in docs.render_references(uncalibrated)
    assert "provisional until calibrated before round 1" in docs.render_rules(uncalibrated)
    receipt = POLICY.similarity.calibration_receipt
    if receipt:
        assert f"calibrated before A1, receipt `{receipt[:12]}`" in committed("RULES.md")


def test_references_name_data_the_receipt_did_not_calibrate(fixture_mount) -> None:
    """M6: given a mount, REFERENCES checks that the receipt's runs read its data; on other data
    it publishes that this data is not calibrated, so a data change shows as drift."""

    sim = POLICY.similarity
    if not sim.calibration_receipt:
        pytest.skip("not calibrated yet")
    receipt = calibration.load_receipt(expected_sha256=sim.calibration_receipt)
    other = docs.render_references(None, fixture_mount)
    assert "Not calibrated for this data" in other and "| Tier |" not in other
    assert receipt["mount"]["data_digest"][:12] in other
    assert docs.render(fixture_mount)[(docs.DOCS_RELATIVE / "REFERENCES.md").as_posix()] == other
    mount = real_mount()
    if mount is not None:  # the mount DATA.md names holds the receipt's data
        assert docs.render_references(None, mount) == committed("REFERENCES.md")


def test_the_playbook_points_to_the_references() -> None:
    assert "REFERENCES.md" in committed("PLAYBOOK.md")
    assert "REFERENCES.md" in docs.render_playbook()


def test_rules_render_the_thresholds_in_force() -> None:
    text = docs.render_rules(patched(similarity={"cosine_threshold": 0.7}))
    assert "cosine S ≥ 0.7," in text


# --------------------------------------------------------------------------------------------------
# TAXONOMY


def test_every_family_appears_in_taxonomy() -> None:
    text = committed("TAXONOMY.md")
    for fid, label in POLICY.taxonomy.families:
        assert f"| `{fid}` | {label} |" in text, fid
    assert set(docs.FAMILY_NOTES) == {fid for fid, _ in POLICY.taxonomy.families}


def _thesis(inputs: list[str], horizon: str) -> dict:
    """A minimal valid thesis around one signal."""

    fid = POLICY.taxonomy.families[-1][0]
    return {
        "primary_family": fid,
        "secondary_families": [],
        "direction": thesis.DIRECTIONS[0],
        "mechanism": "a mechanism",
        "signals": [{"inputs": inputs, "horizon": horizon, "transform": "rank"}],
        "data_used": [thesis.DATA_SOURCES[0]],
        "selection_rule": "a rule",
        "stop_logic": "a stop",
        "regime_expectations": dict.fromkeys(regimes.LABELS, "an expectation"),
        "falsifier": "a falsifier",
    }


def test_taxonomy_states_the_token_rules_signal_tokens_applies() -> None:
    text = committed("TAXONOMY.md")
    weekly = {thesis.signal_tokens(_thesis(["x"], h)) for h in ("7d", "1 week", "168h")}
    assert len(weekly) == 1  # one token for the three spellings
    (token,) = next(iter(weekly))
    assert f"are all `{token.split('|')[2]}`" in text
    hyphen = thesis.signal_tokens(_thesis(["z-score"], "1h"))
    plain = thesis.signal_tokens(_thesis(["zscore"], "1h"))
    assert hyphen != plain  # folded to "_", not dropped
    (folded,) = hyphen
    assert f"`z-score` is `{folded.split('|')[0]}` and differs from `zscore`" in text


def test_taxonomy_states_what_follows_the_last_loop_and_the_canonical_form() -> None:
    """Task 30 fix round 3 (N6, R-STUCK-THESIS, R-STUCK-OFF-CAP, R-THESIS-CANONICAL): the last loop
    is never an elimination."""

    text = committed("TAXONOMY.md")
    assert "not eliminated" in text and "last registered thesis" in text
    assert "off the family cap" in text and "near-duplicate check applies" in text
    assert "canonical form" in text and "NFKC" in text and "printable ASCII" in text
    assert "a repeated input or signal counts once" in text  # Task 30 fix rounds 4-5 (P3, Q2)
    assert "a repeated source or family is refused" in text
    assert "Every limit applies to that canonical form" in text and "authoritative" in text  # Q3
    assert "no longer sent to the reviewers" in text  # R-NO-REVIEW-OFF-CAP
    assert "runs exactly the organizer's check" in text  # R-ONE-THESIS-PATH
    charter = CHARTER.read_text(encoding="utf-8")
    assert "seated off the family cap" in charter and "one canonical form" in charter
    assert "one thesis check" in charter and "printable ASCII" in charter


def test_taxonomy_states_the_thesis_and_the_collision_rules() -> None:
    text = committed("TAXONOMY.md")
    for name in (*thesis.THESIS_FIELDS, *thesis.SIGNAL_FIELDS, *thesis.DIRECTIONS):
        assert f"`{name}`" in text, name
    for name in (*thesis.DATA_SOURCES, *regimes.LABELS):
        assert f"`{name}`" in text, name
    taxonomy = POLICY.taxonomy
    assert f"{taxonomy.jaccard_collision:g}" in text
    # R-REVIEW-ALL-SAME-FAMILY: every undecided same-family pair is reviewed, whatever its overlap.
    assert "Every other pair sharing a primary family, whatever its overlap" in text
    assert f"An overlap from {taxonomy.jaccard_review_floor:g}" not in text
    assert f"{taxonomy.mechanism_max_chars} characters" in text
    assert f"{POLICY.budget.rethesis_minutes} min" in text


# --------------------------------------------------------------------------------------------------
# PLAYBOOK


def subcommands(parser: argparse.ArgumentParser, prefix: str = "t8"):
    """``(command path, parser, help)`` for every (nested) subcommand of the kit's parser."""

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            helps = {choice.dest: choice.help for choice in action._choices_actions}
            for name, sub in action.choices.items():
                path = f"{prefix} {name}"
                yield path, sub, helps[name]
                yield from subcommands(sub, path)


def test_playbook_command_reference_matches_the_kit_parser(monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "1000")  # argparse wraps a usage line at the terminal width
    text = committed("PLAYBOOK.md")
    reference = text[text.index("## Command reference") :]
    commands = list(subcommands(kit.build_parser()))
    headings = re.findall(r"^### `(t8 [a-z ]+)`$", reference, flags=re.MULTILINE)
    assert headings == [path for path, _, _ in commands]
    for path, sub, help_text in commands:
        start = reference.index(f"### `{path}`\n")
        end = reference.find("\n### ", start + 1)
        section = reference[start : end if end != -1 else len(reference)]
        assert sub.format_usage().strip() in section, path
        assert help_text in section, path
        if sub.description:
            assert " ".join(sub.description.split()) in " ".join(section.split()), path
        for action in sub._actions:
            if action.help in (None, argparse.SUPPRESS) or isinstance(
                action, argparse._HelpAction | argparse._SubParsersAction
            ):
                continue
            name = action.option_strings[0] if action.option_strings else action.dest
            assert f"`{name}" in section, (path, name)
            assert action.help in section, (path, name)
    for flag in HIDDEN_FLAGS:
        assert flag not in text


def test_playbook_states_the_working_rules() -> None:
    text = committed("PLAYBOOK.md")
    budget = POLICY.budget
    for needle in (
        f"{budget.research_hours_per_round:g} h",
        "thesis",
        "t8 integrity",
        "t8 submit",
        "t8 done",
        "Engineer",
        "t8eda",
        "forbidden-import",
        f"{kit.EXIT_DEADLINE}",
        *(f"`{name}/`" for name in docs.lane_dirs()),
        f"## The lane (`{jail.JAIL_LANE}`)",
    ):
        assert needle in text, needle
    writes = f"`t8 submit` writes `{kit.CANDIDATES}/`, `{kit.SUBMISSIONS}/`, `{kit.OUTBOX}/`"
    assert writes in text


# --------------------------------------------------------------------------------------------------
# CHARTER and every doc


def test_charter_records_the_spec_sections_and_the_amendment() -> None:
    text = CHARTER.read_text(encoding="utf-8")
    for section in range(2, 11):
        assert re.search(rf"^## {section}\. ", text, flags=re.MULTILINE), section
    assert re.search(r"^## Amendments", text, flags=re.MULTILINE)
    assert "sha256" in text and "A1" in text  # the policy is bound by A1, not by this file
    assert f"**R15** {POLICY.budget.concurrency} teams research at a time" in text
    budget, host = POLICY.budget, POLICY.host
    amendment = f"{budget.concurrency} teams at a time on {host.organizer_max_cpus} CPUs."
    assert amendment in text
    assert "two teams" not in text and "two CPUs" not in text  # rendered, not typed
    assert f"{POLICY.host.organizer_max_cpus} CPUs" in text
    assert f"{len(POLICY.teams)} teams" in text


TEAM_BLIND = re.compile(r"\b(?:V[1-6]|CUP-?\d+|top50|top40-v[1-6]|team-\d\d)\b", re.IGNORECASE)
SECRET = re.compile(r"@gmail|sk-ant|OAUTH|[0-9a-f]{40}", re.IGNORECASE)
# An absolute host path: a slash that starts a path segment and is not a jail path a team uses.
HOST_PATH = re.compile(r"(?<![\w.\]>)])/(?!work/|clock\b)[A-Za-z_][\w.-]*/")


@pytest.mark.parametrize("name", [*kit_build.DOC_NAMES, docs.CHARTER_NAME])
def test_docs_hold_no_secret(name) -> None:
    path = CHARTER if name == docs.CHARTER_NAME else DOCS_DIR / name
    text = path.read_text(encoding="utf-8")
    hits = [m.group(0) for m in SECRET.finditer(text) if m.group(0) not in policy_sha256()]
    if name == "DATA.md":  # the mount id is a 64-hex name, not a secret
        mount_id = docs.data_mount_id(text)
        hits = [hit for hit in hits if mount_id is None or hit not in mount_id]
    assert hits == []
    assert HOST_PATH.findall(text) == []


def test_the_host_path_scan_sees_host_paths() -> None:
    for host in ("see /home/u/x", "at /tmp/a/b", "(/data/top40v8/x)", "`/root/x/y`"):
        assert HOST_PATH.search(host), host
    for inside in ("`/work/kit/docs`", "mean / std", "1/n", "long/short", "`runs/<seq>/`"):
        assert not HOST_PATH.search(inside), inside


@pytest.mark.parametrize("name", kit_build.DOC_NAMES)
def test_team_docs_name_no_team_and_no_earlier_edition(name) -> None:
    text = committed(name)
    assert TEAM_BLIND.findall(text) == []


# RULES is over its ~12 KB target: the carries bind about 60 statements to it, and fix round 1
# added the prohibition paragraph, the full-IS sentence and the asset-name and file-API rules.
DOC_BUDGET = {"RULES.md": 20_000, "PLAYBOOK.md": 8_000, "DATA.md": 8_000, "REFERENCES.md": 6_000}


@pytest.mark.parametrize(("name", "limit"), DOC_BUDGET.items())
def test_docs_stay_readable(name, limit) -> None:
    assert len(committed(name).encode("utf-8")) <= limit


def test_every_doc_says_it_is_generated() -> None:
    for name in kit_build.DOC_NAMES:
        if name == "DATA.md" and docs.data_mount_id(committed(name)) is None:
            assert "binding pending" in committed(name) and "before activation" in committed(name)
        elif name == "REFERENCES.md" and not POLICY.similarity.calibration_receipt:
            assert "V8 calibration has not run" in committed(name)
        else:
            assert "docs --write" in committed(name), name
    assert "docs --write" in CHARTER.read_text(encoding="utf-8")
