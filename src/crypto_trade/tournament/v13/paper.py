"""Full-account paper continuation with durable publication and canonical origin replay.

This module reads already supplied data. It never acquires data, calls a model, sends an order,
installs a service or grants its own launch authority. Learned state is rebuilt from the frozen
origin; a checkpoint alone cannot initialize an arbitrary learned strategy.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import math
import os
import stat
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.artifacts import atomic_json, canonical, digest, snapshot_bundle
from crypto_trade.tournament.v9.broker import cancellation
from crypto_trade.tournament.v9.coupled import run_coupled
from crypto_trade.tournament.v9.engine import EngineConfig, EngineState
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.store import APPEND_LOG, ARRAYS, CausalStore

from .design import interval, validate_design
from .evidence import _locked, _read, _write_once
from .paths import private_root
from .policy import engine_policy
from .qualification import implementation_identity, read_frame, verify_report
from .runtime import ROOT, require_runtime

FRAMES = (
    "hourly_equity",
    "daily_returns",
    "fills",
    "funding",
    "events",
    "positions",
    "exposures",
    "books",
)
_TIMES = {
    "funding": "funding_time",
    "membership": "week",
    "notices": "announced_at",
    "klines_1m_events": "open_time",
    "exits": "exit_time",
    "terminations": "last_real_bar",
}


def now():
    return pd.Timestamp.now(tz="UTC").as_unit("us")


def _time(value, *, hourly=False):
    stamp = pd.Timestamp(value)
    if (
        pd.isna(stamp)
        or stamp.tzinfo is None
        or str(stamp.tz) != "UTC"
        or (hourly and stamp != stamp.floor("h"))
    ):
        raise ValueError(
            "paper timestamps must be explicit UTC, with whole-hour account boundaries"
        )
    return stamp.as_unit("us")


def _file(path):
    path = Path(path)
    if path != path.resolve() or not path.is_file():
        raise ValueError("paper artifacts require real regular files without aliases")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("paper artifacts require regular single-link files")
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def _artifact(entry):
    path = Path(entry["path"])
    if _file(path) != entry:
        raise ValueError("committed paper artifact changed")
    return path


def _chain(root, name):
    path = root / (name + ".jsonl")
    if path.exists() or path.is_symlink():
        _file(path)
    return hashchain.read_chain(path)


def _put(root, name, value):
    if (root / name).exists():
        if _read(root, name)[0] != value:
            raise ValueError("canonical recovery cannot rewrite an earlier artifact")
    else:
        _write_once(root, name, value)


def _append(root, name, value):
    chain = _chain(root, name)
    return hashchain.append(root / (name + ".jsonl"), [value], chain=chain)[-1]


def _frames(run):
    frames = {
        name: getattr(run.simulation, name) for name in FRAMES if name not in ("books", "positions")
    }
    frames.update(positions=run.simulation.weekly_positions, books=run.stream.to_frame())
    return frames


def _lines(frame):
    if isinstance(frame, pd.Series):
        frame = frame.reset_index()
    return [canonical(row) + b"\n" for row in strict_json(frame.to_dict("records"))]


def _fingerprint(lines):
    return hashlib.sha256(b"".join(lines)).hexdigest()


def _guard(path):
    try:
        return private_root(path)
    except ValueError:
        return private_root(path, synthetic=True)


def _data_stamp(store, *, symbols=None, rows=None):
    """Commit observable array prefixes, including only already mature OI buckets."""
    symbols = list(store.symbols) if symbols is None else symbols
    rows = len(store.hours) if rows is None else rows
    columns = [store.symbols.index(name) for name in symbols]
    lag = store.manifest["oi_available_lag_minutes"]
    oi_rows = max(0, math.ceil(rows - 1 - lag / 60))
    arrays = {
        name: hashlib.sha256(
            np.ascontiguousarray(
                store.raw_array(name)[: oi_rows if name.startswith("oi/") else rows, columns]
            ).tobytes()
        ).hexdigest()
        for name in ARRAYS
    }
    through = store.start + pd.Timedelta(hours=rows)
    tables = {}
    for name, column in _TIMES.items():
        frame = store.raw_table(name)
        frame = frame[(frame[column] < through) & frame.symbol.isin(symbols)]
        tables[name] = digest(strict_json(frame.to_dict("records")))
    contracts = store.raw_table("contracts")
    contracts = contracts.loc[
        contracts.symbol.isin(symbols),
        ["symbol", "base", "onboard_time", "first_bar", "eligible", "reasons"],
    ]
    tables["contracts"] = digest(strict_json(contracts.to_dict("records")))
    body = dict(
        id=store.id,
        root=str(store.root),
        kind=store.kind,
        start=store.start.isoformat(),
        end=through.isoformat(),
        symbols=symbols,
        rows=rows,
        arrays=arrays,
        tables=tables,
    )
    if store.kind == "forward":
        chain = hashchain.read_chain(store.root / APPEND_LOG)
        body.update(
            base=store.manifest["base"],
            append_entries=len(chain),
            append_head=hashchain.head(chain),
        )
    return body


def _store(store, release, previous=None):
    root = private_root(store.root, synthetic=release["synthetic"])
    current = CausalStore.open(root, kind=store.kind, verify=True)
    if (
        current.id != store.id
        or store.transform is not None
        or store.kind not in ("generation", "forward")
    ):
        raise ValueError("paper data changed or is not an authentic complete store")
    if store.kind == "forward" and store.manifest["base"] != release["binding"]["data"]:
        raise ValueError("paper forward seed differs from the frozen historical generation")
    if not release["synthetic"]:
        if store.kind != "forward" or store.manifest["base"] != release["binding"]["data"]:
            raise ValueError(
                "actual paper requires the V13 generation's verified native forward lineage"
            )
        if store.end > now().floor("h"):
            raise ValueError("paper data contains a bar that has not closed in observed UTC time")
    elif store.id != release["binding"]["data"] and previous is None and store.kind != "forward":
        raise ValueError("synthetic baseline must start at its frozen historical generation")
    if previous is not None:
        if store.start != _time(previous["start"]) or store.end < _time(previous["end"]):
            raise ValueError("paper data coverage or history moved backwards")
        if not set(previous["symbols"]) <= set(store.symbols):
            raise ValueError("paper data lost a historically held or visible symbol")
        prefix = _data_stamp(store, symbols=previous["symbols"], rows=previous["rows"])
        if prefix["arrays"] != previous["arrays"] or prefix["tables"] != previous["tables"]:
            raise ValueError("paper data revised a committed historical observation")
        if previous["kind"] == "forward":
            chain = hashchain.read_chain(store.root / APPEND_LOG)
            if (
                store.kind != "forward"
                or str(store.root) != previous["root"]
                or store.manifest["base"] != previous["base"]
                or len(chain) < previous["append_entries"]
                or hashchain.head(chain[: previous["append_entries"]]) != previous["append_head"]
            ):
                raise ValueError("paper append lineage rolled back or changed")
    return _data_stamp(store)


def _verify(root, worker):
    release, _ = _read(root, "release.json")
    if (
        release.get("schema") != "top40-v13-paper-release-v1"
        or release["mode"] != "paper_only"
        or release["account_reset"] is not False
    ):
        raise ValueError("invalid V13 full-account paper release")
    private_root(root, synthetic=release["synthetic"])
    design = validate_design(release["design"], require_frozen=not release["synthetic"])
    policy = engine_policy(design, team=release["team"])
    expected_python = ROOT / ".venv/bin/python"
    if not release["synthetic"]:
        from .release import load_release

        prepared = load_release(_artifact(release["artifacts"]["research_release"]))
        prepared.verify()
        expected_python = prepared.worker.python
    if (
        worker.configuration != release["configuration"]
        or worker.sdk_package != "t13sdk"
        or worker.cpus != (18,)
        or worker.python != expected_python
        or (not release["synthetic"] and worker.sandbox != "bwrap")
        or implementation_identity(worker=worker, policy=policy)
        != release["binding"]["implementation"]
    ):
        raise ValueError("paper executable, SDK, configuration or implementation changed")
    for entry in release["artifacts"].values():
        _artifact(entry)
    if release["artifacts"]["source"]["sha256"] != release["binding"]["source"]:
        raise ValueError("paper source artifact differs from the original source freeze")
    if (
        digest(design) != release["binding"]["design"]
        or digest(release["configuration"]) != release["binding"]["configuration"]
    ):
        raise ValueError("paper design or configuration differs from the historical freeze")
    return release, policy


def _publications(root):
    chain = _chain(root, "publication")
    release = digest(_read(root, "release.json")[0])
    marker, _ = _read(root, "publication-ack.json")
    positions = {entry["hash"]: i for i, entry in enumerate(chain)}
    if marker["head"] != hashchain.ZERO and marker["head"] not in positions:
        raise ValueError("acknowledged publication log was rolled back")
    if (root / "status.json").exists():
        status, _ = _read(root, "status.json")
        head = status["publication_head"]
        if head != hashchain.ZERO and (
            head not in positions or positions[head] > positions.get(marker["head"], -1)
        ):
            raise ValueError("publication acknowledgement rolled back beyond published status")
    books = {}
    for key, identity in marker["books"].items():
        if identity not in positions or positions[identity] > positions.get(marker["head"], -1):
            raise ValueError("staged publication cannot acquire execution authority")
        entry = chain[positions[identity]]
        intent, _ = _read(root, entry["intent"]["path"])
        if digest(intent) != entry["intent"]["sha256"] or intent["decision_time"] != key:
            raise ValueError("acknowledged publication lost its original durable intent")
        if entry["release"] != release or intent["release"] != release:
            raise ValueError("publication belongs to a different paper release")
        if (
            entry["status"] not in ("published", "missed")
            or (entry["status"] == "missed" and entry["positions"])
            or (
                entry["status"] == "published"
                and (intent["status"] != "published" or entry["positions"] != intent["positions"])
            )
            or _time(entry["published_at"]) < _time(intent["prepared_at"])
        ):
            raise ValueError("publication authority differs from the actual durable ready book")
        books[key] = entry
    return marker, books


def _stored(root):
    chain = _chain(root, "execution")
    release = digest(_read(root, "release.json")[0])
    marker, _ = _read(root, "execution-ack.json")
    entries = {entry["hash"]: entry for entry in chain}
    authority = []
    head = marker["head"]
    while head != hashchain.ZERO:
        if head not in entries or any(entry["hash"] == head for entry in authority):
            raise ValueError("acknowledged execution log was lost or rolled back")
        entry = entries[head]
        if entry["release"] != release:
            raise ValueError("execution belongs to a different paper release")
        for artifact in entry["artifacts"]:
            _artifact(artifact)
        EngineState.from_json(entry["state"])
        authority.append(entry)
        head = entry["parent_execution"]
    authority.reverse()
    if authority and authority[-1]["through"] != marker["through"]:
        raise ValueError("execution acknowledgement boundary changed")
    if (root / "status.json").exists():
        status, _ = _read(root, "status.json")
        if status["execution_head"] not in {
            hashchain.ZERO,
            *(entry["hash"] for entry in authority),
        }:
            raise ValueError("execution log rolled back beyond its published status")
    return marker, authority


def _confined(report):
    if type(report.get("landlock")) is not int or report["landlock"] < 1:
        raise ValueError("actual paper strategy worker lacks OS confinement")


def _run(
    root,
    release,
    policy,
    store,
    worker,
    end,
    *,
    publications=None,
    checkpoints=(),
    include_end=False,
):
    deadline = time.monotonic() + release["limits"]["maximum_tick_seconds"]

    def bounded():
        if time.monotonic() > deadline:
            raise TimeoutError("paper replay exceeded its frozen cycle bound")

    times = {
        key: dict(status="missed", recorded_at=entry["published_at"])
        if entry["status"] == "missed"
        else entry["published_at"]
        for key, entry in (publications or {}).items()
    }
    with cancellation(bounded):
        return run_coupled(
            _artifact(release["artifacts"]["source"]),
            store,
            start=_time(release["origin"]),
            end=end,
            worker=worker,
            cost_multiplier=1.0,
            training_start=interval(release["design"]["calendar"]["training"])[0],
            warmup_start=interval(release["design"]["data"]["coverage"])[0],
            horizon_days=release["design"]["calendar"]["label_horizon_days"],
            refit_weeks=release["design"]["execution"]["refit_weeks"],
            config=EngineConfig(**release["design"]["execution"]["engine_config"]),
            policy=policy,
            publication_times=times,
            checkpoint_times=checkpoints,
            on_up=None if release["synthetic"] else _confined,
            failure_root=root / "dependency-failures",
            decision_at_end=include_end,
        )


def _historical(release, run):
    report = verify_report(
        _artifact(release["artifacts"]["historical_report"]), binding=release["binding"]
    )
    directory = Path(release["artifacts"]["historical_report"]["path"]).parent / "cost-1.0"
    for name, frame in _frames(run).items():
        old = read_frame(directory, name, dtype=str, keep_default_na=False)
        current = pd.read_csv(io.StringIO(frame.to_csv()), dtype=str, keep_default_na=False)
        if not old.equals(current):
            raise ValueError("historical full-account prefix changed: " + name)
    expected = json.loads((directory / "final_account.json").read_text())
    if run.simulation.final_state.to_json() != expected:
        raise ValueError("historical cash, holdings, stops or governor state changed")
    checkpoints = json.loads((directory / "checkpoints.json").read_text())
    if any(run.checkpoints.get(key) != value for key, value in checkpoints.items()):
        raise ValueError("historical full-account seam checkpoint changed")
    if report["phase"] != "catchup" or not report["continuous_accounts"]:
        raise ValueError("paper requires completed catch-up with the original full account")


def _prefix(run, committed):
    lines = {name: _lines(frame) for name, frame in _frames(run).items()}
    for entry in committed:
        if run.checkpoints.get(entry["through"]) != entry["state"]:
            raise ValueError("committed complete account changed at a continuation seam")
        if any(run.checkpoints.get(key) != state for key, state in entry["checkpoints"].items()):
            raise ValueError("committed historical checkpoint changed")
        for name, record in entry["prefixes"].items():
            if (
                len(lines[name]) < record["rows"]
                or _fingerprint(lines[name][: record["rows"]]) != record["sha256"]
            ):
                raise ValueError("committed continuation prefix changed: " + name)
    return lines


def _commit(root, release, run, stamp, data, committed, *, publication_head):
    lines = _prefix(run, committed)
    prior = committed[-1] if committed else None
    chain = _chain(root, "execution")
    (root / "cycles").mkdir(exist_ok=True, mode=0o700)
    directory = Path(tempfile.mkdtemp(prefix=str(len(chain)) + "-", dir=root / "cycles"))
    artifacts = []
    for name, rows in lines.items():
        start = prior["prefixes"][name]["rows"] if prior else 0
        target = directory / (name + ".jsonl")
        with target.open("xb") as stream:
            stream.write(b"".join(rows[start:]))
            stream.flush()
            os.fsync(stream.fileno())
        target.chmod(0o400)
        artifacts.append(_file(target))
    state = run.simulation.final_state.to_json()
    _write_once(
        directory,
        "account.json",
        dict(state=state, checkpoints=run.checkpoints, learned_identity=run.learned_identity),
    )
    artifacts.append(_file(directory / "account.json"))
    body = dict(
        schema="top40-v13-paper-execution-v1",
        release=digest(release),
        at=stamp.isoformat(),
        through=state["time"],
        parent_execution=prior["hash"] if prior else hashchain.ZERO,
        publication_head=publication_head,
        state=state,
        data=data,
        artifacts=artifacts,
        checkpoints=run.checkpoints,
        prefixes={
            name: dict(rows=len(rows), sha256=_fingerprint(rows)) for name, rows in lines.items()
        },
        learned_identity=run.learned_identity,
        account_reset=False,
    )
    entry = _append(root, "execution", body)
    if not release["synthetic"]:
        start = max(
            _time(prior["through"]) if prior else _time(release["origin"]),
            _time(release["forward_start"]),
        )
        end = _time(state["time"])
        if start < end:
            from .exposure import record
            from .release import load_release

            prepared = load_release(_artifact(release["artifacts"]["research_release"]))
            record(
                prepared.root / "exposure",
                prefix=prepared.artifacts["exposures"],
                binding=prepared.binding,
                operation_id="paper:" + entry["hash"],
                actor="paper:" + release["team"],
                purpose="forward_observation",
                period=dict(start=start.isoformat(), end=end.isoformat()),
                source_evidence="continuous execution journal hash " + entry["hash"],
            )
    atomic_json(root / "execution-ack.json", dict(head=entry["hash"], through=state["time"]))
    return entry


def bootstrap(
    root,
    *,
    historical_report,
    binding,
    design,
    store,
    source,
    worker,
    configuration,
    selection,
    limits,
    release_path=None,
    authorization_path=None,
):
    """Prepare or canonically finish a selected full account; never install a service."""
    require_runtime()
    synthetic = binding["classification"] == "synthetic"
    root = private_root(root, synthetic=synthetic)
    design = validate_design(design, require_frozen=not synthetic)
    selection_path = private_root(selection, synthetic=synthetic)
    selected = json.loads(_artifact(_file(selection_path)).read_text())
    required = {
        "schema",
        "team",
        "candidate",
        "historical_identity",
        "forward_start",
        "user_selected",
        "user_words",
        "statistical_eligibility",
        "account_reset",
        "mode",
    }
    if (
        set(selected) != required
        or selected["schema"] != "top40-v13-paper-selection-v1"
        or selected["user_selected"] is not True
        or not selected["user_words"]
        or selected["account_reset"] is not False
        or selected["mode"] != "paper_only"
        or type(selected["statistical_eligibility"]) is not bool
        or selected["team"] not in [item["team"] for item in design["roster"]["assignments"]]
    ):
        raise PermissionError("paper requires explicit user selection with unchanged full account")
    report = verify_report(historical_report, binding=binding)
    if selected["historical_identity"] != report["identity"]:
        raise ValueError("selection names different completed historical evidence")
    if (
        set(limits) != {"watermark_hours", "maximum_tick_seconds"}
        or type(limits["watermark_hours"]) is not int
        or not 0 <= limits["watermark_hours"] <= 24
        or type(limits["maximum_tick_seconds"]) not in (int, float)
        or not 0 < limits["maximum_tick_seconds"] <= 3600
    ):
        raise ValueError("explicit bounded paper data watermark and replay clock are required")
    policy = engine_policy(design, team=selected["team"])
    if not synthetic and limits["watermark_hours"] != policy.lifecycle.paper_watermark_hours:
        raise ValueError(
            "paper watermark differs from the retained observed-notice availability ABI"
        )
    if (
        digest(design) != binding["design"]
        or digest(configuration) != binding["configuration"]
        or hashlib.sha256(Path(source).read_bytes()).hexdigest() != binding["source"]
        or implementation_identity(worker=worker, policy=policy) != binding["implementation"]
    ):
        raise ValueError(
            "paper source, configuration, design or runtime differs from historical freeze"
        )
    artifacts = dict(historical_report=_file(historical_report), selection=_file(selection_path))
    if not synthetic:
        if release_path is None or authorization_path is None:
            raise PermissionError(
                "user selection and separate paper launch authority are both required"
            )
        from .release import require_paper

        require_paper(
            release_path,
            authorization_path,
            team=selected["team"],
            candidate=selected["candidate"],
            historical_identity=report["identity"],
            binding=binding,
            selection_identity=digest(selected),
        )
        artifacts.update(
            research_release=_file(release_path), authorization=_file(authorization_path)
        )
    activation = _time(selected["forward_start"], hourly=True)
    catchup = _time(report["period"]["end"], hourly=True)
    if activation <= catchup:
        raise ValueError("forward observation must follow completed historical catch-up")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _locked(root):
        if not (root / "release.json").exists() and activation <= now():
            raise ValueError(
                "initial paper activation must be in the future; retain the original clock on retry"
            )
        _, snapshot = snapshot_bundle(source, root / "bundles", configuration)
        artifacts["source"] = _file(snapshot)
        body = dict(
            schema="top40-v13-paper-release-v1",
            mode="paper_only",
            synthetic=synthetic,
            binding=binding,
            design=design,
            configuration=configuration,
            team=selected["team"],
            candidate=selected["candidate"],
            selection_identity=digest(selected),
            limits=limits,
            origin=report["period"]["start"],
            catchup_end=catchup.isoformat(),
            forward_start=activation.isoformat(),
            account_reset=False,
            artifacts=artifacts,
            user_selected=True,
            statistical_eligibility=selected["statistical_eligibility"],
            launch_authority=not synthetic,
            prepared_at=(
                _read(root, "release.json")[0]["prepared_at"]
                if (root / "release.json").exists()
                else now().isoformat()
            ),
        )
        _put(root, "release.json", body)
        release, policy = _verify(root, worker)
        data = _store(store, release)
        if not (root / "publication-ack.json").exists():
            _put(root, "publication-ack.json", dict(head=hashchain.ZERO, books={}))
        if not (root / "execution-ack.json").exists():
            _put(root, "execution-ack.json", dict(head=hashchain.ZERO, through=catchup.isoformat()))
        _, committed = _stored(root)
        if not committed:
            checkpoints = json.loads(
                (Path(historical_report).parent / "cost-1.0/checkpoints.json").read_text()
            )
            run = _run(
                root,
                release,
                policy,
                store,
                worker,
                catchup,
                checkpoints=[_time(key) for key in checkpoints],
            )
            _historical(release, run)
            _commit(root, release, run, now(), data, [], publication_head=hashchain.ZERO)
        return dict(
            root=str(root),
            release=digest(release),
            account_reset=False,
            current_account_through=catchup.isoformat(),
            historical_identity=report["identity"],
            synthetic=synthetic,
            user_selected=True,
            statistical_eligibility=selected["statistical_eligibility"],
            launch_authority=not synthetic,
            service_started=False,
        )


def _window(run, start, end, release, kind):
    if start >= end:
        return dict(
            status="not_run",
            period=dict(start=start.isoformat(), end=end.isoformat()),
            evidence_class=kind,
        )
    sim = run.simulation
    opening = (
        release["design"]["execution"]["engine_config"]["initial_equity"]
        if start == _time(release["origin"])
        else float(sim.hourly_equity.loc[start])
    )
    hourly = sim.hourly_equity.loc[
        (sim.hourly_equity.index > start) & (sim.hourly_equity.index <= end)
    ]
    path = np.r_[opening, hourly.to_numpy()]
    returns = pd.Series(
        np.divide(path[1:], path[:-1], out=np.ones(len(hourly)), where=path[:-1] > 0) - 1,
        index=hourly.index - pd.Timedelta(hours=1),
    )
    daily = sim.daily_returns.loc[
        (sim.daily_returns.index >= start.ceil("D"))
        & (sim.daily_returns.index + pd.Timedelta(days=1) <= end)
    ]
    deviation = float(daily.std(ddof=1)) if len(daily) > 1 else 0.0
    weeks = []
    for week, values in returns.groupby(
        returns.index.normalize() - pd.to_timedelta(returns.index.weekday, unit="D")
    ):
        lo, hi = max(start, week), min(end, week + pd.Timedelta(days=7))
        weeks.append(
            dict(
                start=lo.isoformat(),
                end=hi.isoformat(),
                hours=len(values),
                partial=len(values) != 168,
                net_return=float(np.prod(1 + values.to_numpy()) - 1),
            )
        )
    fills = sim.fills[(sim.fills.time >= start) & (sim.fills.time < end)]
    funding = sim.funding[(sim.funding.time >= start) & (sim.funding.time < end)]
    return dict(
        status="observed",
        period=dict(start=start.isoformat(), end=end.isoformat()),
        timezone="UTC",
        end_exclusive=True,
        evidence_class="organizer_synthetic_" + kind if release["synthetic"] else kind,
        cost_multiplier=1.0,
        costs="execution fees, slippage, impact and actual funding included",
        opening_equity=opening,
        closing_equity=float(path[-1]),
        net_return=float(path[-1] / opening - 1) if opening > 0 else None,
        maximum_hourly_drawdown=float(np.max(1 - path / np.maximum.accumulate(path)))
        if opening > 0
        else None,
        complete_utc_days=len(daily),
        net_daily_sharpe=float(daily.mean() / deviation * math.sqrt(365))
        if deviation > 1e-15
        else None,
        sharpe_annualization_days=365,
        risk_free_daily=0,
        partial_day_excluded_from_daily_sharpe=end != end.floor("D") or start != start.floor("D"),
        fills=len(fills),
        fill_cost=float(fills.cost.sum()),
        funding=float(funding.amount.sum()),
        weeks=weeks,
        full_account_continuation=True,
    )


def _tick(root, *, store, worker):
    """Read supplied data, publish actual-ready books, and commit only completed new hours."""
    require_runtime()
    root = Path(root)
    root = private_root(root, synthetic=_read(root, "release.json")[0]["synthetic"])
    with _locked(root):
        release, policy = _verify(root, worker)
        marker, committed = _stored(root)
        if not committed:
            raise ValueError("finish bootstrap by canonical retry before paper ticks")
        publication_marker, published = _publications(root)
        stamp = now()
        if stamp < _time(committed[-1]["at"]):
            raise ValueError("paper host clock moved backwards")
        data = _store(store, release, committed[-1]["data"])
        if not release["synthetic"]:
            from crypto_trade.tournament.v9.desk import delist_watch, live_append

            from .paper_data import require_current
            from .release import load_release

            prepared = load_release(_artifact(release["artifacts"]["research_release"]))
            protected = committed[-1]["state"]
            require_current(
                prepared,
                store.root.parent,
                data=store.id,
                held=set(protected["holdings"])
                | set(protected["pending"])
                | set(protected["deferred"]),
            )

            log = private_root(store.root.parent / "notices/notices.jsonl")
            _file(log)
            notices = delist_watch.read_notices_log(log, full=True)
            if delist_watch.health_of(notices, stamp).state != "OK":
                raise ValueError("paper lifecycle detector is stale")
            live_append.check_notices_binding(
                hashchain.read_chain(store.root / APPEND_LOG), notices
            )
        stop = min(
            store.end, (stamp - pd.Timedelta(hours=release["limits"]["watermark_hours"])).floor("h")
        )
        through = _time(marker["through"])
        if stop < through:
            raise ValueError("paper completed boundary moved backwards")
        if not set(committed[-1]["state"]["holdings"]) <= set(store.symbols):
            raise ValueError("paper data lost held-symbol coverage")
        activation = _time(release["forward_start"])
        delay = pd.Timedelta(
            hours=release["design"]["execution"]["engine_config"]["execution_delay_hours"]
        )
        include_end = stop.weekday() == 0 and stop == stop.normalize() and stop < store.end
        weeks = pd.date_range(
            _time(release["origin"]),
            stop,
            freq="W-MON",
            inclusive="both" if include_end else "left",
            unit="us",
        )
        missing = [
            week
            for week in weeks
            if week + delay >= activation and week.isoformat() not in published
        ]
        tentative = dict(published)
        for week in missing:
            tentative[week.isoformat()] = dict(
                status="missed" if stamp > week + delay else "published",
                published_at=stamp.isoformat(),
            )
        checkpoints = sorted(
            {_time(key) for entry in committed for key in entry["checkpoints"]}
            | {_time(entry["through"]) for entry in committed}
            | {stop}
            | ({_time(release["forward_start"])} if activation <= stop else set())
        )
        run = _run(
            root,
            release,
            policy,
            store,
            worker,
            stop,
            publications=tentative,
            checkpoints=checkpoints,
            include_end=include_end,
        )
        _prefix(run, committed)
        weeks_by_time = {week.decision_time: week for week in run.stream.weeks}
        for week in missing:
            decision = weeks_by_time[week]
            status = tentative[week.isoformat()]["status"]
            if status == "published" and decision.status != "valid":
                raise ValueError("paper decision is invalid; original account remains committed")
            intent = dict(
                decision_time=week.isoformat(),
                positions=[]
                if status == "missed"
                else [dataclasses.asdict(p) for p in decision.book.positions],
                status=status,
                release=digest(release),
                prepared_at=stamp.isoformat(),
            )
            relative = (
                "intents/" + week.strftime("%Y%m%dT%H%M%SZ") + "-" + digest(intent)[:16] + ".json"
            )
            _put(root, relative, intent)
            ready = now()
            status = "missed" if ready > week + delay else status
            if ready < stamp or ready.ceil("h") < stop:
                raise ValueError("publication cannot backdate a completed paper hour")
            entry = _append(
                root,
                "publication",
                dict(
                    schema="top40-v13-paper-publication-v1",
                    decision_time=week.isoformat(),
                    positions=intent["positions"] if status == "published" else [],
                    status=status,
                    published_at=ready.isoformat(),
                    intent=dict(path=relative, sha256=digest(intent)),
                    release=digest(release),
                ),
            )
            publication_marker["books"][week.isoformat()] = entry["hash"]
            publication_marker["head"] = entry["hash"]
        if missing:
            atomic_json(root / "publication-ack.json", publication_marker)
            publication_marker, published = _publications(root)
            run = _run(
                root,
                release,
                policy,
                store,
                worker,
                stop,
                publications=published,
                checkpoints=checkpoints,
                include_end=include_end,
            )
        for week in run.stream.weeks:
            entry = published.get(week.decision_time.isoformat())
            if entry is not None:
                positions = (
                    []
                    if week.book is None
                    else [dataclasses.asdict(p) for p in week.book.positions]
                )
                if (
                    positions != entry["positions"]
                    or week.execution_time != _time(entry["published_at"]).ceil("h")
                    or (entry["status"] == "published" and week.status != "valid")
                ):
                    raise ValueError("replayed book differs from exact acknowledged publication")
        _prefix(run, committed)
        current = CausalStore.open(store.root, kind=store.kind, verify=True)
        if current.id != data["id"]:
            raise ValueError("paper data generation changed during the cycle")
        if stop > through or missing:
            entry = _commit(
                root,
                release,
                run,
                now(),
                data,
                committed,
                publication_head=publication_marker["head"],
            )
            marker = dict(head=entry["hash"], through=entry["through"])
        historical = _time(release["catchup_end"])
        reports = dict(
            historical=_window(
                run, _time(release["origin"]), historical, release, "retrospective_historical"
            ),
            bridge=_window(run, historical, min(stop, activation), release, "unscored_bridge"),
            forward=_window(run, activation, max(stop, activation), release, "forward_paper"),
        )
        status = dict(
            schema="top40-v13-paper-status-v1",
            mode="paper_only",
            synthetic=release["synthetic"],
            at=now().isoformat(),
            execution_head=marker["head"],
            publication_head=publication_marker["head"],
            current_account_through=stop.isoformat(),
            account=run.simulation.final_state.to_json(),
            state="account_halted"
            if run.simulation.final_state.halted or run.simulation.final_state.operational_halt
            else "waiting_for_data"
            if store.end
            < (stamp - pd.Timedelta(hours=release["limits"]["watermark_hours"])).floor("h")
            else "running"
            if stop > activation
            else "waiting_for_forward",
            user_selected=True,
            statistical_eligibility=release["statistical_eligibility"],
            launch_authority=release["launch_authority"],
            reports=reports,
            data_through=store.end.isoformat(),
            data_identity=store.id,
            real_orders=False,
            model_calls_during_trading=False,
        )
        atomic_json(root / "status.json", status)
        return status


def tick(root, *, store, worker):
    """Retain every cycle attempt; a refusal leaves the acknowledged account untouched."""
    require_runtime()
    root = _guard(root)
    release, _ = _read(root, "release.json")
    root = private_root(root, synthetic=release["synthetic"])
    with _locked(root):
        started = _append(
            root, "attempts", dict(status="started", at=now().isoformat(), data=store.id)
        )
    try:
        result = _tick(root, store=store, worker=worker)
    except BaseException as error:
        with _locked(root):
            _append(
                root,
                "attempts",
                dict(
                    status="refused",
                    at=now().isoformat(),
                    started=started["hash"],
                    error_type=type(error).__name__,
                    original_clock_preserved=True,
                    acknowledged_account=_read(root, "execution-ack.json")[0],
                ),
            )
        raise
    with _locked(root):
        _append(
            root,
            "attempts",
            dict(
                status="completed",
                at=now().isoformat(),
                started=started["hash"],
                execution_head=result["execution_head"],
            ),
        )
    return result


def report(root, *, worker):
    """Verify and read the last committed report without executing or reopening evaluations."""
    root = _guard(root)
    _verify(root, worker)
    marker, committed = _stored(root)
    publication, _ = _publications(root)
    status, _ = _read(root, "status.json")
    if (
        not committed
        or status["execution_head"] != marker["head"]
        or status["publication_head"] != publication["head"]
        or status["account"] != committed[-1]["state"]
        or status["current_account_through"] != marker["through"]
    ):
        raise ValueError("paper status has not acknowledged the complete committed account")
    return status


def serve(root, *, store_root, worker, poll_seconds, max_cycles=None):
    """A callable foreground loop over a separately supplied store; no scheduler is armed."""
    if (
        type(poll_seconds) not in (int, float)
        or not 0 < poll_seconds <= 60
        or (max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1))
    ):
        raise ValueError(
            "bounded explicit paper polling and optional positive cycle count required"
        )
    root = _guard(root)
    release, _ = _read(root, "release.json")
    store_root = private_root(store_root, synthetic=release["synthetic"])
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        kind = json.loads(_artifact(_file(store_root / "manifest.json")).read_text())["kind"]
        result = tick(
            root, store=CausalStore.open(store_root, kind=kind, verify=True), worker=worker
        )
        cycles += 1
        if max_cycles is None or cycles < max_cycles:
            time.sleep(poll_seconds)
    return result
