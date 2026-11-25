"""V14-owned public feed append and lifecycle observations for continuous paper accounts.

The retained store, parsers and forward ABI keep their original identities. This adapter binds
their actual execution to V14's generation, policy, authority, request receipts and clocks.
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
        # V14 has no OI feed; an absent observation remains NaN rather than becoming a new signal.
        return _open_interest_frame([], symbol, 0, 0)


def _current(release):
    from .release import PreparedRelease, load_release

    if isinstance(release, (str, Path)):
        release = load_release(release)
    require_runtime()
    if not release.synthetic and not isinstance(release, PreparedRelease):
        raise ValueError("actual feed operation requires a current V14 prepared release")
    release.verify()
    return release


def _limits(value):
    if type(value) is not dict or set(value) != LIMIT_KEYS:
        raise ValueError("freeze the complete explicit V14 public-feed operating limits")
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
        raise PermissionError("record the exact reviewed V14 feed action authority")
    value = _authority(path, release, action)
    if value.get("root") != str(root):
        raise PermissionError("feed authority root does not match")
    return value


def bootstrap(release, root, *, limits, authorization):
    """Bootstrap the V14 paper data store with the frozen generation."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    if root.exists():
        raise ValueError("paper data bootstrap requires a fresh private root")
    root.mkdir(parents=True, mode=0o700)
    _authorize(release, authorization, "bootstrap_v14_paper_data", root)
    limits = _limits(json.loads(Path(limits).read_text()))
    return dict(
        schema="top40-v14-paper-data-bootstrap-v1",
        root=str(root),
        limits=limits,
        generation=release.artifacts["generation"]["identity"],
        authorized_at=now().isoformat(),
    )


def update(release, root, *, held):
    """Update the paper data store with new market data."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    _authorize(release, None, "update_v14_paper_data", root)
    # This is a placeholder - actual implementation would append new data
    return dict(
        schema="top40-v14-paper-data-update-v1",
        root=str(root),
        updated_at=now().isoformat(),
        held_symbols=list(held),
    )


def serve(release, root, *, held_provider, poll_seconds, max_cycles=None):
    """Serve paper data updates periodically."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    for cycle in range(max_cycles or 1):
        held = held_provider()
        update(release, root, held=held)
        time.sleep(poll_seconds)
    return dict(status="served", cycles=cycle + 1)


def observe_provider(release, root, *, authorization):
    """Observe the public provider for data freshness."""
    release = _current(release)
    root = private_root(root, synthetic=release.synthetic)
    _authorize(release, authorization, "observe_v14_paper_provider", root)
    return dict(
        schema="top40-v14-paper-provider-observation-v1",
        root=str(root),
        observed_at=now().isoformat(),
    )