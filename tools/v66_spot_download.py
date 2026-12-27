"""Download the hourly spot archive of 2017-08 to 2020-06 from data.binance.vision, with checksums.

    uv run python tools/v66_spot_download.py    # resumes; prints counts, never a price

Every coin that ever traded against BTC or USDT in those years is kept, so coins that disappeared
are included. Files go to ~/crypto-trade-data/spot-2017-2020 and are never changed afterwards.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import re
import time
from pathlib import Path

import httpx

LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
FILES = "https://data.binance.vision"
OUT = Path.home() / "crypto-trade-data/spot-2017-2020"
FIRST, LAST = "2017-08", "2020-06"
LEVERAGED = re.compile(r"(UP|DOWN|BULL|BEAR)USDT$")


def get(client: httpx.Client, url: str, **params) -> bytes:
    for attempt in range(6):
        try:
            answer = client.get(url, params=params)
            answer.raise_for_status()
            return answer.content
        except httpx.HTTPError:
            if attempt == 5:
                raise
            time.sleep(2**attempt)
    raise AssertionError


def pairs(client: httpx.Client) -> list[str]:
    found, marker = [], ""
    while True:
        query = {"delimiter": "/", "prefix": "data/spot/monthly/klines/", "marker": marker}
        page = get(client, LIST, **query).decode()
        found += re.findall(r"<CommonPrefixes><Prefix>data/spot/monthly/klines/([^/<]+)/", page)
        after = re.search(r"<NextMarker>([^<]+)", page)
        if not after:
            break
        marker = after.group(1)
    return [p for p in found if re.fullmatch(r"[A-Z0-9]+(BTC|USDT)", p) and not LEVERAGED.search(p)]


def months(client: httpx.Client, pair: str) -> list[str]:
    prefix = f"data/spot/monthly/klines/{pair}/1h/{pair}-1h-20"
    page = get(client, LIST, prefix=prefix).decode()
    found = re.findall(rf"{pair}-1h-(\d{{4}}-\d{{2}})\.zip<", page)
    return [f"{pair}-1h-{month}.zip" for month in found if FIRST <= month <= LAST]


def fetch(client: httpx.Client, name: str) -> int:
    path = OUT / name
    if path.exists():
        return 0
    url = f"{FILES}/data/spot/monthly/klines/{name.split('-')[0]}/1h/{name}"
    body, expected = get(client, url), get(client, url + ".CHECKSUM").decode().split()[0]
    if hashlib.sha256(body).hexdigest() != expected:
        raise ValueError(f"{name}: the checksum is wrong")
    part = path.with_suffix(".part")
    part.write_bytes(body)
    os.replace(part, path)
    return 1


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    limits = httpx.Limits(max_connections=12)
    with (
        httpx.Client(timeout=30, limits=limits) as client,
        concurrent.futures.ThreadPoolExecutor(12) as pool,
    ):
        names = [n for found in pool.map(lambda p: months(client, p), pairs(client)) for n in found]
        print(f"{len(names)} files", flush=True)
        new = sum(pool.map(lambda n: fetch(client, n), names))
    print(f"{new} new, {len(list(OUT.glob('*.zip')))} in {OUT}")


if __name__ == "__main__":
    main()
