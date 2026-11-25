"""A2.2: a byte-identical-prefix extension inherits the source-neutral calibration binding.

Free synthetic calibration (declare experiments=2). The binding's criteria / statistical_design exclude
the data instance (identity + coverage), so an extension keeps them and the frozen experiment stays valid
— a re-bind, never a paid re-run. qualify_release re-verifies the extension proof on the actual
generations, so an arbitrary refetched generation (same policy, different history) cannot inherit.
Adversarial cases: a non-extension generation and a forged prefix hash are both refused.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9 import acceptance as acc
from crypto_trade.tournament.v9.synthetic import make_fixture_store
from crypto_trade.tournament.v16 import calibration as cal
from crypto_trade.tournament.v16.release import criterion_identity
from crypto_trade.tournament.v16.synthetic import fixture_design

_HOUR_US = 3_600_000_000
_FIXTURE_START = pd.Timestamp("2000-01-03", tz="UTC")


def _extend(gen: Path, dest: Path, extra_hours: int = 168) -> Path:
    """Append empty hours preserving the prefix, reseal hash-valid (the appender's array extension)."""

    shutil.copytree(gen, dest)
    dest.chmod(0o755)
    for path in dest.rglob("*"):
        path.chmod(0o644 if path.is_file() else 0o755)
    hours = np.load(dest / "hours.npy")
    symbols = json.loads((dest / "symbols.json").read_text())
    width = len(symbols)
    new = np.arange(hours[-1] + _HOUR_US, hours[-1] + _HOUR_US * (extra_hours + 1), _HOUR_US, dtype=np.int64)
    for name in acc.BAR_ARRAYS:
        old = np.load(dest / "bars" / f"{name}.npy")
        np.save(dest / "bars" / f"{name}.npy", np.concatenate([old, np.full((extra_hours, width), np.nan)]))
    np.save(dest / "hours.npy", np.concatenate([hours, new]))
    traded = np.load(dest / "traded.npy")
    np.save(dest / "traded.npy", np.concatenate([traded, np.zeros((extra_hours, width), dtype=bool)]))
    for name in ("oi.npy", "oi_value.npy"):
        path = dest / "oi" / name
        if path.is_file():
            old = np.load(path)
            np.save(path, np.concatenate([old, np.full((extra_hours, width), np.nan)]))
    manifest = json.loads((dest / "manifest.json").read_text())
    manifest["end"] = (pd.Timestamp(int(new[-1]), unit="us", tz="UTC") + pd.Timedelta(hours=1)).isoformat()
    manifest["shape"] = [len(hours) + extra_hours, width]
    files = {}
    for path in sorted(dest.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        entry = {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if path.suffix == ".npy":
            array = np.load(path, mmap_mode="r")
            entry["dtype"] = str(array.dtype)
            entry["shape"] = list(array.shape)
        files[str(path.relative_to(dest))] = entry
    manifest["files"] = files
    body = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    identity = hashlib.sha256(body).hexdigest()
    (dest / "manifest.json").write_bytes(body)
    final = dest.parent / identity
    dest.rename(final)
    return final


def _child_design(dp: dict, child_id: str, bound_sha: str) -> dict:
    dc = copy.deepcopy(dp)
    dc["data"]["identity"] = child_id
    # extend the coverage extent (still covers every calendar phase); the policy is unchanged
    dc["data"]["coverage"]["end"] = (_FIXTURE_START + pd.Timedelta(weeks=17)).isoformat()
    dc["calibration"] = bound_sha
    dc["evidence_policy"]["calibration"] = bound_sha
    return dc


@pytest.fixture(scope="module")
def setup(tmp_path_factory):
    root = tmp_path_factory.mktemp("cal-extension")
    parent = make_fixture_store(root / "gen", n_symbols=45, weeks=60, start="2021-01-04", seed=0)
    child = _extend(parent, root / "child-work", extra_hours=168)
    dp = fixture_design(parent.name)
    experiment = root / "experiment"
    cal.declare(experiment, design=dp, experiments=2, maximum_seconds=20, synthetic=True)
    entry = cal.execute(experiment, design=dp)
    bound = cal.bind_calibration(root / "bound", design=dp, experiment=entry, synthetic=True)
    return SimpleNamespace(parent=parent, child=child, dp=dp, bound=bound)


def _release(setup, dc, extension):
    return SimpleNamespace(
        design=dc,
        synthetic=True,
        artifacts=dict(
            calibration=setup.bound,
            generation=dict(path=str(setup.child / "manifest.json")),
        ),
        extension=extension,
    )


def test_identities_are_source_neutral(setup):
    dc = _child_design(setup.dp, setup.child.name, setup.bound["sha256"])
    assert criterion_identity(setup.dp) == criterion_identity(dc)
    assert cal.statistical_identity(setup.dp) == cal.statistical_identity(dc)


def test_binding_records_the_calibrated_generation(setup):
    binding = json.loads(Path(setup.bound["path"]).read_text())
    assert binding["calibrated_generation"] == setup.parent.name
    assert binding["criteria"] == criterion_identity(setup.dp)


def test_extension_inherits_binding_without_recalibration(setup):
    dc = _child_design(setup.dp, setup.child.name, setup.bound["sha256"])
    extension = acc.extension_record(setup.parent, setup.child)
    result = cal.qualify_release(_release(setup, dc, extension))  # must not raise
    assert result["scope"] == "frozen_field_evidence_gates"
    assert dc["calibration"] == setup.bound["sha256"]  # the binding file is unchanged
    assert extension["prefix_hash"] == acc.prefix_hash(setup.parent, len(np.load(setup.parent / "hours.npy")))


def test_non_extension_generation_is_refused(setup):
    dc = _child_design(setup.dp, setup.child.name, setup.bound["sha256"])
    with pytest.raises(ValueError, match="extension"):
        cal.qualify_release(_release(setup, dc, None))


def test_forged_prefix_hash_is_refused(setup):
    dc = _child_design(setup.dp, setup.child.name, setup.bound["sha256"])
    extension = acc.extension_record(setup.parent, setup.child)
    extension["prefix_hash"] = "f" * 64
    with pytest.raises(ValueError, match="prefix hash"):
        cal.qualify_release(_release(setup, dc, extension))


def test_policy_change_does_not_inherit(setup):
    # the binding is source-neutral, not policy-neutral: a criterion change must still break it
    dc = _child_design(setup.dp, setup.child.name, setup.bound["sha256"])
    dc["execution"]["universe_rule"]["size"] = 20
    assert criterion_identity(dc) != criterion_identity(setup.dp)
    extension = acc.extension_record(setup.parent, setup.child)
    with pytest.raises(ValueError, match="frozen criteria"):
        cal.qualify_release(_release(setup, dc, extension))