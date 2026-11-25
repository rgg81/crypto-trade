import hashlib
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from crypto_trade.tournament.v9.statistics import stationary_mean_lower_bound
from crypto_trade.tournament.v10 import power_pilot
from crypto_trade.tournament.v10.plan import Interval
from crypto_trade.tournament.v10.policy import OuterPolicy


def test_pilot_is_reproducible_monotone_and_keeps_the_whole_field_denominator():
    policy = OuterPolicy(91, 0.1, 0.0, bootstrap_samples=100)
    values = np.random.default_rng(1).normal(0.001, 0.01, 728)
    result = power_pilot.study(values, policy, days=364, candidates=2, experiments=5)
    assert result == power_pilot.study(values, policy, days=364, candidates=2, experiments=5)
    rates = [row["field_any_pass_rate"] for row in result["rows"]]
    assert rates == sorted(rates)
    assert result["alpha"] == 0.005
    assert all(
        row["field_monte_carlo_interval_95"][0]
        <= row["field_any_pass_rate"]
        <= row["field_monte_carlo_interval_95"][1]
        for row in result["rows"]
    )
    options = dict(alpha=0.025, samples=100, expected_block=14, seed=20261030)
    assert stationary_mean_lower_bound(values[:364] + 0.002, **options) == pytest.approx(
        stationary_mean_lower_bound(values[:364], **options) + 0.002, abs=1e-14
    )
    with pytest.raises(ValueError, match="nonconstant"):
        power_pilot.study(np.zeros(728), policy, days=364)
    with pytest.raises(ValueError, match="dimensions"):
        power_pilot.study(values, policy, days=True)


def test_training_benchmark_excludes_outside_hours_and_refuses_a_missing_hour(
    tmp_path, monkeypatch
):
    path = tmp_path / "raw/fixture.zip"
    path.parent.mkdir()
    path.write_bytes(b"organizer-only archive parser fixture")
    identity = hashlib.sha256(path.read_bytes()).hexdigest()
    sidecar = path.with_suffix(".CHECKSUM")
    sidecar.write_text(f"{identity}  BTCUSDT-1h-2022-10.zip\n")
    monkeypatch.setattr(
        power_pilot,
        "ArchiveStore",
        lambda _: SimpleNamespace(
            record=lambda key: dict(status="ok", sha256=identity),
            path=lambda key: path,
            checksum_path=lambda key: sidecar,
        ),
    )
    times = pd.date_range("2022-10-02", "2022-10-06", inclusive="left", tz="UTC", freq="h")
    frame = pd.DataFrame(
        dict(
            open_time=times,
            open=100.0,
            close=np.where(times.day == 3, 110.0, np.where(times.day == 4, 120.0, 10000.0)),
        )
    )
    monkeypatch.setattr(power_pilot, "read_kline_zip", lambda *a, **kw: frame)
    training = Interval("2022-10-03T00:00:00Z", "2022-10-05T00:00:00Z")
    values, inputs = power_pilot.benchmark_returns(path.parent, training, synthetic=True)
    assert values.to_list() == pytest.approx([0.1, 120 / 110 - 1])
    assert inputs == [dict(path=str(path), sha256=identity)]
    frame.drop(frame.index[30], inplace=True)
    with pytest.raises(ValueError, match="every hour"):
        power_pilot.benchmark_returns(path.parent, training, synthetic=True)
