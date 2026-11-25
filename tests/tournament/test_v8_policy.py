"""The V8 typed policy: frozen to the leaves, hash-stable, and internally consistent."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys

import pandas as pd
import pytest

from crypto_trade.tournament.v8.policy import POLICY, Policy, policy_dict, policy_sha256


def _leaves(value: object, path: str = "POLICY"):
    if dataclasses.is_dataclass(value):
        for field in dataclasses.fields(value):
            yield from _leaves(getattr(value, field.name), f"{path}.{field.name}")
    elif isinstance(value, tuple):
        for index, item in enumerate(value):
            yield from _leaves(item, f"{path}[{index}]")
    else:
        yield path, value


def test_policy_is_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        POLICY.edition = "x"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        POLICY.windows.is_start = "2021-04-12"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        POLICY.limits.max_abs_weight = 0.5  # type: ignore[misc]


def test_every_leaf_is_an_immutable_scalar() -> None:
    # A frozen dataclass holding a list or dict would still be mutable through that container.
    leaves = list(_leaves(POLICY))
    assert len(leaves) > 50
    for path, value in leaves:
        assert isinstance(value, str | int | float | bool), path


def test_policy_sha256_is_stable() -> None:
    digest = policy_sha256()
    assert len(digest) == 64
    int(digest, 16)
    assert digest == policy_sha256() == policy_sha256(POLICY) == policy_sha256(Policy())


def test_policy_sha256_changes_with_any_value() -> None:
    digest = policy_sha256()
    assert policy_sha256(dataclasses.replace(POLICY, edition="x")) != digest
    nested = dataclasses.replace(POLICY, costs=dataclasses.replace(POLICY.costs, fee_bps=5.5))
    assert policy_sha256(nested) != digest


def test_policy_sha256_is_the_same_in_a_fresh_interpreter() -> None:
    code = "from crypto_trade.tournament.v8.policy import policy_sha256; print(policy_sha256())"
    env = {**os.environ, "PYTHONHASHSEED": "4242"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    )
    assert result.stdout.strip() == policy_sha256()


def test_policy_dict_covers_every_section_and_is_json_ready() -> None:
    body = policy_dict()
    assert set(body) == {field.name for field in dataclasses.fields(Policy)}
    assert body["edition"] == "top40-v8"
    assert json.loads(json.dumps(body))["windows"]["is_start"] == "2021-04-05"


def test_fifteen_teams() -> None:
    assert len(POLICY.teams) == 15
    assert len(set(POLICY.teams)) == 15
    assert POLICY.teams[0] == "team-01"
    assert POLICY.teams[-1] == "team-15"


def test_book_limits_are_feasible() -> None:
    limits = POLICY.limits
    assert (
        limits.min_positions * limits.min_abs_weight
        <= 1
        <= (limits.max_positions * limits.max_abs_weight)
    )
    assert limits.max_positions == int(1 / limits.min_abs_weight)
    assert limits.min_positions <= limits.max_positions
    assert limits.min_stop < limits.max_stop


def test_every_window_date_is_a_monday_except_warmup_start() -> None:
    windows = POLICY.windows
    checked = []
    for field in dataclasses.fields(windows):
        if field.name == "warmup_start":
            continue
        value = getattr(windows, field.name)
        for date in value if isinstance(value, tuple) else (value,):
            stamp = pd.Timestamp(date)
            assert stamp.weekday() == 0, (field.name, date)
            assert stamp == stamp.normalize(), (field.name, date)
            checked.append(date)
    assert len(checked) == 4 + 6 + 5


def test_windows_are_ordered_and_each_fold_list_starts_its_stage() -> None:
    windows = POLICY.windows
    warmup, first, is_start, holdout, catchup = (
        pd.Timestamp(windows.warmup_start),
        pd.Timestamp(windows.first_monday),
        pd.Timestamp(windows.is_start),
        pd.Timestamp(windows.holdout_start),
        pd.Timestamp(windows.catchup_start),
    )
    # decision index 0 is the first Monday of the warm-up
    assert warmup <= first < warmup + pd.Timedelta(days=7)
    assert first <= is_start < holdout < catchup
    for starts, lo, hi in (
        (windows.is_fold_starts, is_start, holdout),
        (windows.holdout_fold_starts, holdout, catchup),
    ):
        stamps = [pd.Timestamp(s) for s in starts]
        assert stamps[0] == lo
        assert stamps == sorted(set(stamps))
        assert stamps[-1] < hi


def test_scoring_references_only_computed_cost_multipliers() -> None:
    ladder = POLICY.costs.cost_multipliers
    assert POLICY.scoring.rank_cost_multiplier in ladder
    assert POLICY.scoring.fold_cost_multiplier in ladder
    assert POLICY.scoring.is_min_positive_folds <= len(POLICY.windows.is_fold_starts)
    assert POLICY.scoring.holdout_min_positive_folds <= len(POLICY.windows.holdout_fold_starts)
    assert POLICY.scoring.desks <= POLICY.scoring.finalists


def test_agents_and_proxy_match_the_global_constraints() -> None:
    assert POLICY.agents.model == "gpt-6.1-sol"
    assert POLICY.agents.researcher_effort == "max"
    assert POLICY.agents.engineer_effort == "max"
    assert POLICY.agents.organizer_effort == "max"
    assert POLICY.agents.cli_version == "0.163.0"
    assert POLICY.proxy_url == "http://127.0.0.1:8000"


def test_taxonomy_family_codes_run_f01_to_f14() -> None:
    codes = [code for code, _ in POLICY.taxonomy.families]
    assert codes == [f"F{i:02d}" for i in range(1, 15)]
