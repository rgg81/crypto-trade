"""Reuse the append-only market store and lifecycle detector; V11 does not collect OI."""

import time

import pandas as pd

from crypto_trade.tournament.v9.acquire import notices
from crypto_trade.tournament.v9.acquire.proxy import ProxyClient, _open_interest_frame
from crypto_trade.tournament.v9.desk import delist_watch, live_append
from crypto_trade.tournament.v11.paths import private_root
from crypto_trade.tournament.v11.policy import ENGINE_POLICY, require_runtime


class PaperProxy(ProxyClient):
    def open_interest_hist(self, symbol, *, start, end, period="5m"):
        # V11 qualified without OI: preserve missing observations rather than add a new feature.
        return _open_interest_frame([], symbol, 0, 0)


def update(*, root, held=(), log=print):
    import json

    from .release import artifact
    from .service import file_entry

    require_runtime()
    root = private_root(root)
    bootstrap = json.loads(artifact(file_entry(root / "bootstrap.json")).read_text())
    base = artifact(bootstrap["generation"]).parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + 1800
    with PaperProxy(deadline_monotonic=deadline) as proxy:
        path = root / "notices/notices.jsonl"
        with delist_watch.locked(path), notices.make_client(timeout=15) as cms:
            report = delist_watch.watch_once(
                path,
                proxy=proxy,
                cms_client=cms,
                now=pd.Timestamp.now(tz="UTC"),
                deadline_monotonic=time.monotonic() + 90,
            )
        log(f"detector complete={report.complete} cms_complete={report.cms_complete}")
        if not report.complete:
            raise RuntimeError("live lifecycle detector is not current")
        return live_append.append_live(
            base,
            root / "forward",
            proxy=proxy,
            now=pd.Timestamp.now(tz="UTC"),
            held=held,
            notices_log=path,
            armed=True,
            rule=ENGINE_POLICY.universe,
            log=log,
        )
