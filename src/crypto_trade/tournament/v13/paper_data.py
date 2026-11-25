"""V13-owned public feed append and lifecycle observations for continuous paper accounts.

The retained store, parsers and forward ABI keep their original identities. This adapter binds
their actual execution to V13's generation, policy, authority, request receipts and clocks.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pandas as pd

from crypto_trade.tournament.v9 import hashchain
from crypto_trade.tournament.v9.acquire import notices
from crypto_trade.tournament.v9.acquire.proxy import CLOSED_GRACE, ProxyClient, _open_interest_frame
from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.desk import delist_watch, forward_store, live_append
from crypto_trade.tournament.v9.simulation import strict_json
from crypto_trade.tournament.v9.store import ARRAYS, CausalStore

from .evidence import _locked, _read, _write_once
from .paper import _file, _time, now
from .paths import private_root
from .runtime import ROOT, require_runtime

OBSERVATION_TTL_SECONDS = 86_400
LIMIT_KEYS = {
    "proxy_url",
    "request_timeout_seconds",
    "maximum_update_seconds",
    "detector_seconds",
    "pace_seconds",
    "minimum_free_bytes",
    "maximum_gap_hours",
}


class PaperProxy(ProxyClient):
    def open_interest_hist(self, symbol, *, start, end, period="5m"):
        # V13 has no OI feed; an absent observation remains NaN rather than becoming a new signal.
        return _open_interest_frame([], symbol, 0, 0)


def _current(release):
    from .release import PreparedRelease, load_release

    if isinstance(release, (str, Path)):
        release = load_release(release)
    require_runtime()
    if not release.synthetic and not isinstance(release, PreparedRelease):
        raise ValueError("actual feed operation requires a current V13 prepared release")
    release.verify()
    return release


def _limits(value):
    if type(value) is not dict or set(value) != LIMIT_KEYS:
        raise ValueError("freeze the complete explicit V13 public-feed operating limits")
    if type(value["proxy_url"]) is not str or not value["proxy_url"]:
        raise ValueError("declare the actual local public proxy route")
    bounds = {
        "request_timeout_seconds": (1, 60),
        "maximum_update_seconds": (1, 3600),
        "detector_seconds": (1, 180),
        "pace_seconds": (0, 10),
        "minimum_free_bytes": (0, 1 << 50),
        "maximum_gap_hours": (1, 24 * 31),
    }
    for name, (lo, hi) in bounds.items():
        number = value[name]
        if type(number) not in (int, float) or not math.isfinite(number) or not lo <= number <= hi:
            raise ValueError("invalid public-feed bound: " + name)
    if value["detector_seconds"] > value["maximum_update_seconds"]:
        raise ValueError("detector deadline must fit the whole update deadline")
    return json.loads(json.dumps(value))


def _authorize(release, path, action, root):
    if release.synthetic:
        return None
    from .release import _authority, _verify_route

    if path is None:
        raise PermissionError("record the exact reviewed V13 feed action authority")
    value = _authority(path, release, action)
    if value.get("root") != str(root):
        raise PermissionError("public-feed authority names a different V13 output root")
    review, _ = _read(release.root, "qualified/independent_review.json")
    _verify_route(release, "independent_review", review)
    if review["status"] != "passed":
        raise PermissionError(
            "the current feed source must pass independent review before requests"
        )
    return _file(path)


def _chain(root, name):
    path = root / (name + ".jsonl")
    if path.exists() or path.is_symlink():
        _file(path)
    return hashchain.read_chain(path)


def _append(root, name, payload):
    chain = _chain(root, name)
    return hashchain.append(root / (name + ".jsonl"), [payload], chain=chain)[-1]


def _seed_space(store, root, reserve):
    rows, width = (
        len(store.hours) + forward_store.SPARE_HOURS,
        len(store.symbols) + forward_store.SPARE_SYMBOLS,
    )
    arrays = sum(rows * width * (1 if name == "traded" else 8) for name in ARRAYS)
    tables = sum(path.stat().st_size for path in store.root.glob("*.parquet"))
    required = arrays + tables + int(reserve)
    if shutil.disk_usage(root).free < required:
        raise ValueError("insufficient free space for the V13 forward seed and frozen reserve")
    return dict(
        estimated_seed_bytes=arrays + tables,
        reserve_bytes=int(reserve),
        observed_free_bytes=shutil.disk_usage(root).free,
    )


def bootstrap(release, root, *, limits, authorization=None):
    """Seed or finish this root's original seed; never replace an existing base or account."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    limits = _limits(limits)
    if not release.synthetic and limits["proxy_url"] != release.policy.proxy_url:
        raise ValueError("paper feed route differs from the frozen and observed public proxy")
    authority = _authorize(release, authorization, "operate_v13_paper_data", root)
    store = release.store
    private_root(store.root, synthetic=release.synthetic)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _locked(root):
        body = dict(
            schema="top40-v13-paper-data-start-v1",
            release=release.identity,
            binding=release.binding,
            generation=release.artifacts["generation"],
            v13_policy=digest(dataclasses.asdict(release.policy)),
            forward_abi="retained-top40-v9-forward-v1",
            limits=limits,
            synthetic=release.synthetic,
            open_interest="unavailable_nan_no_requests",
            hourly_mark_feed_used=False,
            authority=authority,
        )
        if (root / "started.json").exists():
            original, _ = _read(root, "started.json")
            if any(original.get(key) != value for key, value in body.items()):
                raise ValueError(
                    "original V13 feed bootstrap identity, limits or authority changed"
                )
        else:
            if any(path.name != ".lock" for path in root.iterdir()):
                raise ValueError(
                    "a fresh paper data root is required; do not adopt an unowned store"
                )
            space = _seed_space(store, root, limits["minimum_free_bytes"])
            _write_once(
                root,
                "started.json",
                body | dict(started_at=now().isoformat(), nonce=secrets.token_hex(16), space=space),
            )
        if not (root / "forward/manifest.json").exists():
            forward_store.seed(store.root, root / "forward", now=now())
        forward = CausalStore.open(root / "forward", kind="forward", verify=True)
        chain = hashchain.read_chain(forward.root / "appendlog.jsonl")
        if forward.manifest["base"] != store.id:
            raise ValueError("forward store was seeded from a different frozen V13 generation")
        original, _ = _read(root, "started.json")
        value = body | dict(
            started_at=original["started_at"],
            nonce=original["nonce"],
            seed_head=chain[0]["hash"],
            seed_end=chain[0]["end"],
            account_reset=False,
            service_started=False,
        )
        if (root / "bootstrap.json").exists():
            if _read(root, "bootstrap.json")[0] != value:
                raise ValueError("canonical feed bootstrap cannot rewrite original seed authority")
        else:
            _write_once(root, "bootstrap.json", value)
        return value


def _verify(release, root):
    value, _ = _read(root, "bootstrap.json")
    if (
        value.get("schema") != "top40-v13-paper-data-start-v1"
        or value["release"] != release.identity
        or value["binding"] != release.binding
        or value["synthetic"] is not release.synthetic
        or value["generation"] != release.artifacts["generation"]
        or value["v13_policy"] != digest(dataclasses.asdict(release.policy))
    ):
        raise ValueError("paper data bootstrap differs from the current frozen V13 release")
    _limits(value["limits"])
    forward = CausalStore.open(root / "forward", kind="forward", verify=True)
    chain = hashchain.read_chain(forward.root / "appendlog.jsonl")
    if (
        forward.manifest["base"] != release.binding["data"]
        or chain[0]["hash"] != value["seed_head"]
    ):
        raise ValueError("paper data base or original append lineage changed")
    if not release.synthetic:
        _authorize(release, value["authority"]["path"], "operate_v13_paper_data", root)
        if _file(value["authority"]["path"]) != value["authority"]:
            raise ValueError("original public-feed action authority changed")
    return value, forward


class _Requests:
    def __init__(self, root, *, classification, clock, deadline, monotonic=time.monotonic):
        self.root, self.classification, self.clock = root, classification, clock
        self.artifacts = []
        self.overall_deadline = self.deadline = deadline
        self.monotonic = monotonic
        self.alarm_active = False

    def request(self, request):
        remaining = self.deadline - self.monotonic()
        if remaining <= 0:
            raise TimeoutError("original public-feed request deadline elapsed")
        if self.alarm_active:
            signal.setitimer(signal.ITIMER_REAL, remaining)
        request.extensions["v13_requested_at"] = self.clock().isoformat()
        request.headers["Accept-Encoding"] = "identity"

    def response(self, response):
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            response.close()
            raise ValueError("bounded public-feed route requires identity response encoding")
        chunks = [response.content] if response.is_stream_consumed else response.iter_raw()
        buffer = bytearray()
        try:
            for chunk in chunks:
                if self.monotonic() >= self.deadline:
                    raise TimeoutError("original public-feed body deadline elapsed")
                if len(buffer) + len(chunk) > 2 << 20:
                    raise ValueError("public response exceeds the fixed two-MiB request envelope")
                buffer.extend(chunk)
        except BaseException as error:
            response.close()
            self._record(response, bytes(buffer), error_type=type(error).__name__)
            raise
        content = bytes(buffer)
        response._content = content
        self._record(response, content)

    def _record(self, response, content, *, error_type=None):
        body = dict(
            schema="top40-v13-public-response-v1",
            classification=self.classification,
            observed_at=self.clock().isoformat(),
            requested_at=response.request.extensions.get("v13_requested_at"),
            method=response.request.method,
            url=str(response.request.url),
            status_code=response.status_code,
            body_sha256=hashlib.sha256(content).hexdigest(),
            body_base64=base64.b64encode(content).decode(),
            body_complete=error_type is None,
            error_type=error_type,
        )
        relative = "requests/" + str(len(self.artifacts)) + ".json"
        _write_once(self.root, relative, body)
        self.artifacts.append(_file(self.root / relative))


@contextlib.contextmanager
def _absolute_deadline(deadline):
    if threading.current_thread() is not threading.main_thread():
        raise ValueError("public-feed operations require the bounded foreground route")
    started = time.monotonic()
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    if previous_timer[0] > 0:
        raise ValueError("public-feed deadline cannot replace an existing caller alarm")

    def expired(signum, frame):
        raise TimeoutError("original public-feed operation deadline elapsed")

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, max(1e-6, deadline - started))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


@contextlib.contextmanager
def _clients(limits, requests, *, provider=None, cms_client=None, clock=None):
    with contextlib.ExitStack() as stack:
        proxy = (
            provider
            if provider is not None
            else stack.enter_context(
                PaperProxy(
                    limits["proxy_url"],
                    timeout=limits["request_timeout_seconds"],
                    pace_seconds=limits["pace_seconds"],
                    deadline_monotonic=requests.overall_deadline,
                )
            )
        )
        if not isinstance(proxy, PaperProxy):
            raise ValueError("paper feed requires the no-OI V13 public proxy adapter")
        cms = (
            cms_client
            if cms_client is not None
            else stack.enter_context(notices.make_client(timeout=limits["request_timeout_seconds"]))
        )
        proxy._http.event_hooks["response"].append(requests.response)
        cms.event_hooks["response"].append(requests.response)
        proxy._http.event_hooks["request"].append(requests.request)
        cms.event_hooks["request"].append(requests.request)
        if clock is not None:
            proxy._wall_now = clock
        with _absolute_deadline(requests.overall_deadline):
            requests.alarm_active = True
            try:
                yield proxy, cms
            finally:
                requests.alarm_active = False
                proxy._http.event_hooks["response"].remove(requests.response)
                cms.event_hooks["response"].remove(requests.response)
                proxy._http.event_hooks["request"].remove(requests.request)
                cms.event_hooks["request"].remove(requests.request)


def update(release, root, *, held=(), provider=None, cms_client=None, clock=None):
    """Observe lifecycle first, then atomically append closed bars and event funding marks."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    if not release.synthetic and any(value is not None for value in (provider, cms_client, clock)):
        raise ValueError("actual public feed routes cannot inject a provider, client or clock")
    clock = clock or now
    held = tuple(sorted(set(held)))
    if any(type(symbol) is not str or not symbol for symbol in held):
        raise ValueError("held coverage must name actual nonempty contract symbols")
    with _locked(root):
        bootstrap_value, prior = _verify(release, root)
        stamp = _time(clock())
        if (
            stamp < prior.end
            or (stamp - prior.end).total_seconds()
            > bootstrap_value["limits"]["maximum_gap_hours"] * 3600
        ):
            raise ValueError(
                "feed update clock or catch-up gap is outside the frozen operating bound"
            )
        attempts = _chain(root, "attempts")
        if attempts and stamp < _time(attempts[-1]["at"]):
            raise ValueError("feed update host clock moved backwards")
        started_monotonic = time.monotonic()
        attempt = _append(
            root,
            "attempts",
            dict(
                status="started",
                at=stamp.isoformat(),
                held=list(held),
                data=prior.id,
                release=release.identity,
                original_bootstrap=bootstrap_value["nonce"],
            ),
        )
        directory = Path(tempfile.mkdtemp(prefix="cycle-", dir=root))
        requests = _Requests(
            directory,
            classification="generated_mock_feed" if release.synthetic else "observed_public_feed",
            clock=clock,
            deadline=started_monotonic + bootstrap_value["limits"]["maximum_update_seconds"],
        )
        try:
            limits = bootstrap_value["limits"]
            with _clients(
                limits,
                requests,
                provider=provider,
                cms_client=cms_client,
                clock=clock if release.synthetic else None,
            ) as (proxy, cms):
                notice_path = root / "notices/notices.jsonl"
                with delist_watch.locked(notice_path):
                    requests.deadline = min(
                        requests.overall_deadline, started_monotonic + limits["detector_seconds"]
                    )
                    watched = delist_watch.watch_once(
                        notice_path,
                        proxy=proxy,
                        cms_client=cms,
                        now=stamp,
                        reference_notices=release.store.raw_table("notices"),
                        clock=clock,
                        deadline_monotonic=requests.deadline,
                        reverify=True,
                    )
                if not watched.complete or not watched.cms_complete or watched.health.state != "OK":
                    raise RuntimeError("current lifecycle observation is incomplete or stale")
                requests.deadline = requests.overall_deadline
                appended = live_append.append_live(
                    release.store.root,
                    root / "forward",
                    proxy=proxy,
                    now=_time(clock()),
                    held=held,
                    notices_log=notice_path,
                    armed=True,
                    rule=release.policy.universe,
                    clock=clock,
                    check_universe=True,
                )
            forward = CausalStore.open(root / "forward", kind="forward", verify=True)
            chain = hashchain.read_chain(forward.root / "appendlog.jsonl")
            notices_chain = delist_watch.read_notices_log(root / "notices/notices.jsonl", full=True)
            live_append.check_notices_binding(chain, notices_chain)
            coverage = {symbol: symbol in appended.fetched for symbol in held}
            body = dict(
                schema="top40-v13-paper-data-cycle-v1",
                release=release.identity,
                binding=release.binding,
                bootstrap=bootstrap_value["nonce"],
                started_at=stamp.isoformat(),
                completed_at=_time(clock()).isoformat(),
                provider_class="generated_mock_feed"
                if release.synthetic
                else "observed_public_feed",
                data=forward.id,
                append_head=hashchain.head(chain),
                detector_head=hashchain.head(notices_chain),
                detector=strict_json(dataclasses.asdict(watched)),
                append=strict_json(dataclasses.asdict(appended)),
                held_coverage=coverage,
                raw_requests=requests.artifacts,
                original_clock_preserved=True,
                open_interest="unavailable_nan_no_requests",
                unused_hourly_mark_requested=False,
                service_live_ready=False,
                account_tick_performed=False,
            )
            _write_once(directory, "receipt.json", body)
            if not all(coverage.values()):
                raise RuntimeError("public feed did not cover every currently held symbol")
            if appended.exit_code or appended.ongoing:
                raise RuntimeError("public append retained unresolved feed alerts")
            _append(
                root,
                "attempts",
                dict(
                    status="completed",
                    at=_time(clock()).isoformat(),
                    started=attempt["hash"],
                    receipt=_file(directory / "receipt.json"),
                ),
            )
            atomic_json(root / "status.json", body | dict(status="current"))
            return body
        except BaseException as error:
            failure = dict(
                schema="top40-v13-paper-data-failure-v1",
                release=release.identity,
                started=attempt["hash"],
                at=_time(clock()).isoformat(),
                error_type=type(error).__name__,
                raw_requests=requests.artifacts,
                original_clock_preserved=True,
                account_reset=False,
                successful_update=False,
            )
            _write_once(directory, "failed.json", failure)
            _append(
                root,
                "attempts",
                dict(
                    status="refused",
                    at=_time(clock()).isoformat(),
                    started=attempt["hash"],
                    receipt=_file(directory / "failed.json"),
                ),
            )
            atomic_json(root / "status.json", failure | dict(status="refused"))
            raise


def serve(
    release,
    root,
    *,
    held_provider,
    poll_seconds,
    max_cycles=None,
    provider=None,
    cms_client=None,
    clock=None,
):
    if (
        type(poll_seconds) not in (int, float)
        or not 0 < poll_seconds <= 300
        or (max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1))
    ):
        raise ValueError("explicit bounded polling and optional positive cycle count required")
    count = 0
    while max_cycles is None or count < max_cycles:
        result = update(
            release,
            root,
            held=held_provider(),
            provider=provider,
            cms_client=cms_client,
            clock=clock,
        )
        count += 1
        if max_cycles is None or count < max_cycles:
            time.sleep(poll_seconds)
    return result


def require_current(release, root, *, data, held):
    """A committed append with missing held coverage or alerts cannot advance an account."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    bootstrap_value, _ = _read(root, "bootstrap.json")
    if (
        bootstrap_value["release"] != release.identity
        or bootstrap_value["binding"] != release.binding
        or bootstrap_value["generation"] != release.artifacts["generation"]
        or bootstrap_value["v13_policy"] != digest(dataclasses.asdict(release.policy))
    ):
        raise ValueError("current feed belongs to a different V13 release or policy")
    attempts = _chain(root, "attempts")
    if not attempts or attempts[-1]["status"] != "completed":
        raise ValueError("the latest feed attempt is incomplete or refused")
    artifact = attempts[-1]["receipt"]
    if _file(artifact["path"]) != artifact:
        raise ValueError("the acknowledged feed receipt changed")
    body = json.loads(Path(artifact["path"]).read_text())
    status, _ = _read(root, "status.json")
    if (
        status.get("status") != "current"
        or {key: value for key, value in status.items() if key != "status"} != body
        or body.get("data") != data
        or body.get("release") != release.identity
        or body.get("binding") != release.binding
        or any(body["held_coverage"].get(symbol) is not True for symbol in held)
        or (not release.synthetic and body["provider_class"] != "observed_public_feed")
        or _time(body["completed_at"]) > now()
    ):
        raise ValueError("no current observed append covers the complete held account")
    for raw in body["raw_requests"]:
        if _file(raw["path"]) != raw:
            raise ValueError("the observed feed response changed")
    return body


def observe_provider(release, *, root, authorization):
    """One fixed unpaid compatibility observation; this does not start a desk or append data."""
    release = _current(release)
    if release.synthetic:
        raise ValueError("mock feeds cannot produce an actual public-provider observation")
    root = private_root(root)
    authority = _authorize(release, authorization, "qualify_v13_paper_feed", root)
    if root.exists():
        raise ValueError("each public observation retains its own original attempt and nonce")
    root.mkdir(parents=True, mode=0o700)
    started = now()
    started_monotonic = time.monotonic()
    nonce = secrets.token_hex(16)
    limits = dict(
        proxy_url=release.policy.proxy_url,
        request_timeout_seconds=15,
        maximum_update_seconds=120,
        detector_seconds=90,
        pace_seconds=0.05,
        minimum_free_bytes=0,
        maximum_gap_hours=1,
    )
    _write_once(
        root,
        "started.json",
        dict(
            release=release.identity,
            binding=release.binding,
            started_at=started.isoformat(),
            nonce=nonce,
            authority=authority,
            limits=limits,
            classification="observed_public_feed",
        ),
    )
    requests = _Requests(
        root,
        classification="observed_public_feed",
        clock=now,
        deadline=started_monotonic + limits["maximum_update_seconds"],
    )
    try:
        with _clients(limits, requests) as (proxy, cms):
            with delist_watch.locked(root / "notices/notices.jsonl"):
                requests.deadline = min(
                    requests.overall_deadline, started_monotonic + limits["detector_seconds"]
                )
                watched = delist_watch.watch_once(
                    root / "notices/notices.jsonl",
                    proxy=proxy,
                    cms_client=cms,
                    now=started,
                    deadline_monotonic=requests.deadline,
                    reference_notices=release.store.raw_table("notices"),
                    reverify=True,
                )
            requests.deadline = requests.overall_deadline
            stop = (started - CLOSED_GRACE).floor("h")
            bars = proxy.klines("BTCUSDT", "1h", stop - pd.Timedelta(hours=2), stop)
            funding = proxy.funding("BTCUSDT", stop - pd.Timedelta(days=1), stop)
        checks = dict(
            detector_current=watched.complete
            and watched.cms_complete
            and watched.health.state == "OK",
            closed_bars=len(bars) == 2,
            event_funding=len(funding) > 0,
            positive_event_marks=bool(len(funding) and (funding.mark_price > 0).all()),
            no_oi_requests=all(
                "openInterestHist" not in json.loads(Path(item["path"]).read_text())["url"]
                for item in requests.artifacts
            ),
            no_unused_hourly_marks=all(
                "markPriceKlines" not in json.loads(Path(item["path"]).read_text())["url"]
                for item in requests.artifacts
            ),
        )
        body = dict(
            schema="top40-v13-public-feed-observation-v1",
            release=release.identity,
            binding=release.binding,
            nonce=nonce,
            started_at=started.isoformat(),
            completed_at=now().isoformat(),
            authority=authority,
            source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            checks=checks,
            status="passed" if all(checks.values()) else "failed",
            classification="observed_public_feed",
            provider="retained_local_binance_proxy_and_public_cms",
            raw_requests=requests.artifacts,
            detector_head=watched.head,
            bars=strict_json(bars.to_dict("records")),
            funding=strict_json(funding.to_dict("records")),
            compatibility_ttl_seconds=OBSERVATION_TTL_SECONDS,
            service_live_ready=False,
            continuous_availability_proven=False,
        )
        _write_once(root, "observation.json", body)
        with _locked(release.root):
            _append(
                release.root,
                "provider-observations",
                dict(release=release.identity, observation=_file(root / "observation.json")),
            )
        return body
    except BaseException as error:
        _write_once(
            root,
            "failed.json",
            dict(
                release=release.identity,
                nonce=nonce,
                error_type=type(error).__name__,
                raw_requests=requests.artifacts,
                original_clock_preserved=True,
                successful_observation=False,
            ),
        )
        raise


def _current_observations(release):
    observations = []
    for entry in _chain(release.root, "provider-observations"):
        artifact = entry["observation"]
        if _file(artifact["path"]) != artifact:
            raise ValueError("recorded public-provider observation changed")
        value = json.loads(Path(artifact["path"]).read_text())
        completed = _time(value["completed_at"])
        age = (now() - completed).total_seconds()
        if (
            value.get("release") != release.identity
            or value.get("binding") != release.binding
            or value.get("source_sha256") != hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
            or value.get("classification") != "observed_public_feed"
            or value.get("status") != "passed"
            or not all(value["checks"].values())
            or not 0 <= age <= OBSERVATION_TTL_SECONDS
        ):
            continue
        directory = private_root(Path(artifact["path"]).parent, synthetic=release.synthetic)
        started, _ = _read(directory, "started.json")
        if (
            started.get("release") != release.identity
            or started.get("binding") != release.binding
            or started.get("nonce") != value["nonce"]
            or started.get("started_at") != value["started_at"]
            or _time(value["started_at"]) > completed
            or started.get("authority") != value["authority"]
            or _file(value["authority"]["path"]) != value["authority"]
            or value.get("compatibility_ttl_seconds") != OBSERVATION_TTL_SECONDS
            or not value.get("raw_requests")
        ):
            raise ValueError("provider observation lost its original bounded authority or clock")
        for raw in value["raw_requests"]:
            if _file(raw["path"]) != raw:
                raise ValueError("raw current provider observation changed")
        observations.append(artifact)
    return observations


def qualification_preflight(release):
    """Missing unobserved prerequisites do not consume an immutable execution attempt."""
    if release.synthetic or _current_observations(release):
        return None
    return (
        "no current fixed public-feed API observation within the frozen "
        "24-hour compatibility window"
    )


def qualify_release(release, *, team=None, authorization=None):
    """Execute fixed generated-feed/account checks and require a current actual API observation."""
    release = _current(release)
    pending = qualification_preflight(release)
    if pending is not None:
        return dict(
            status="not_run",
            execution_admitted=False,
            reason=pending,
            artifacts=[],
            scope="full_account_append_held_stale_restart_and_current_public_api_compatibility",
        )
    temporary = Path(tempfile.mkdtemp(prefix="v13-paper-route-"))
    environment = dict(
        os.environ,
        V13_PAPER_ROUTE_OUT=str(temporary),
        V13_PAPER_ROUTE_BINDING=json.dumps(release.binding),
        V13_PAPER_PROTOCOL_POLICY_SOURCE=json.dumps(
            {key: release.design[key] for key in ("execution", "roster", "research_budget")}
        ),
    )
    command = [
        str(ROOT / ".venv/bin/python"),
        "-m",
        "pytest",
        "-q",
        "tests/tournament/v13/test_paper_data.py::test_full_protocol_receipt[default]",
    ]
    try:
        run = subprocess.run(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        run = subprocess.CompletedProcess(command, 124, stdout=error.stdout or b"")
    release.verify()
    # The child guard must exit before any evidence is copied into the real private release.
    evidence = release.root / "paper-route-execution"
    evidence.mkdir(mode=0o700)
    _write_once(
        evidence,
        "process.json",
        dict(
            command="fixed V13 paper_data full protocol canary",
            exit_code=run.returncode,
            stdout=run.stdout.decode(errors="replace"),
            binding=release.binding,
            tests_sha256=hashlib.sha256(
                (ROOT / "tests/tournament/v13/test_paper_data.py").read_bytes()
            ).hexdigest(),
            program_sources={
                name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                for name in (
                    "tests/tournament/v13/test_paper_data.py",
                    "tests/tournament/v13/test_paper.py",
                    "tests/tournament/v13/conftest.py",
                    "tests/fixtures/top40v9/live_market.py",
                    "tests/fixtures/top40v9/real_paths.py",
                )
            },
        ),
    )
    if (temporary / "protocol.json").exists():
        shutil.copytree(temporary / "evidence", evidence / "raw")
        protocol = json.loads((temporary / "protocol.json").read_text())
        _write_once(evidence, "protocol.json", protocol)
    else:
        protocol = dict(
            status="not_run", reason="fixed protocol canary produced no completed raw evidence"
        )
    observations = _current_observations(release)
    protocol_passed = (
        run.returncode == 0
        and protocol.get("status") == "passed"
        and protocol.get("binding") == release.binding
        and protocol.get("process_restart") is True
        and protocol.get("operating_policy") == digest(dataclasses.asdict(release.policy))
        and bool(protocol.get("checks"))
        and all(value is True for value in protocol["checks"].values())
    )
    observed = bool(observations) or release.synthetic
    status = "failed" if not protocol_passed else "passed" if observed else "not_run"
    summary = dict(
        status=status,
        scope="full_account_append_held_stale_restart_and_current_public_api_compatibility",
        classification="generated_protocol_only"
        if release.synthetic
        else "actual_executed_with_mock_protocol_and_observed_api",
        protocol_status="passed" if protocol_passed else "failed",
        provider_observation_status="passed" if observations else "not_run",
        provider_observation_ttl_seconds=OBSERVATION_TTL_SECONDS,
        service_live_ready=False,
        full_computer_reboot_proven=False,
        continuous_future_availability_proven=False,
        process_restart_proven=protocol_passed and protocol.get("process_restart") is True,
        actual_evidence=dict(
            protocol="executed generated public feed and full-account canary",
            public_api="fresh observed fixed GET receipts" if observations else "not_run",
            economic_generalization_proven=False,
        ),
        binding=release.binding,
        artifacts=[_file(path) for path in sorted(evidence.rglob("*")) if path.is_file()]
        + observations,
    )
    return summary
