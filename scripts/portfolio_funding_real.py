"""Re-price the portfolio's funding using PRODUCTION funding rates, not testnet.

Testnet funding is unrepresentative: the testnet matching engine has thin/synthetic
order books, so its funding rates are distorted (e.g. ESPORTSUSDT pinned at the
-3.75%/8h cap on testnet vs ~+0.05% on production — wrong magnitude AND sign, and
testnet even settles it every 4h vs production's 8h). Testnet-charged funding is
therefore NOT what this book would pay live.

This re-prices each funding settlement at the real production rate. Since
funding = -notional * rate and the position is identical, for each testnet funding
record:

    funding_real = funding_testnet * (rate_prod / rate_testnet)

exactly (the notional cancels). Where production has NO settlement at that timestamp
(testnet's extra 4h intervals), production would charge nothing -> funding_real = 0.

Settlements are sourced from the LIVE testnet income API (fresh every call), NOT the
cost ledger — the ledger only updates when portfolio_cost_tracker.py runs and so can
lag by hours. repriced_funding() is the reusable entry point; portfolio_drawdown_check
imports it to strip the testnet funding artifact out of the strat-equiv DD / cumPnL.

It also prints a forward run-rate: current live positions * current production rate.

  uv run python scripts/portfolio_funding_real.py
  uv run python scripts/portfolio_funding_real.py --since 2026-06-21

Production rates come from https://fapi.binance.com (public, separate host from the
testnet trading IP).
"""

from __future__ import annotations

import bisect
import calendar
import sys
import time
import warnings
from collections import defaultdict

import httpx

warnings.filterwarnings("ignore")

PROD_BASE = "https://fapi.binance.com"
TEST_BASE = "https://testnet.binancefuture.com"
MATCH_TOL_MS = 4 * 60 * 1000  # match a funding record to a rate within +/-4 min


def _funding_history(base: str, symbol: str, start_ms: int) -> dict[int, float]:
    """{fundingTime_ms: rate} for a symbol, paginated forward from start_ms."""
    out: dict[int, float] = {}
    cursor = start_ms
    now = int(time.time() * 1000)
    for _ in range(20):
        try:
            r = httpx.get(
                f"{base}/fapi/v1/fundingRate",
                params={"symbol": symbol, "startTime": cursor, "limit": 1000},
                timeout=20,
            ).json()
        except Exception:  # noqa: BLE001
            break
        if not isinstance(r, list) or not r:
            break
        for x in r:
            out[int(x["fundingTime"])] = float(x["fundingRate"])
        last = max(int(x["fundingTime"]) for x in r)
        if len(r) < 1000 or last >= now:
            break
        cursor = last + 1
    return out


def _match(sorted_times: list[int], rates: dict[int, float], t: int):
    """Nearest funding rate to time t within tolerance, else None."""
    if not sorted_times:
        return None
    i = bisect.bisect_left(sorted_times, t)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(sorted_times):
            dt = abs(sorted_times[j] - t)
            if dt <= MATCH_TOL_MS and (best is None or dt < best[0]):
                best = (dt, sorted_times[j])
    return rates[best[1]] if best else None


def repriced_funding(since_ms: int | None = None) -> list[tuple[int, str, float, float]]:
    """Every funding settlement since since_ms, re-priced at PRODUCTION rates.

    Sources FUNDING_FEE records from the LIVE testnet income API (fresh every call),
    paginated, and re-prices each at the real production rate via
    funding_real = funding_testnet * (rate_prod / rate_testnet) (notional cancels;
    0 where production has no settlement at that ts).

    Returns sorted [(time_ms, symbol, testnet_income, production_income)]. Raises
    RuntimeError on missing creds / income failure — callers fall back to raw.

    Read-only on production (fapi.binance.com fundingRate) + the testnet income API;
    never touches the testnet trading IP's order rate budget.
    """
    from crypto_trade.config import load_settings
    from crypto_trade.live.auth_client import AuthenticatedBinanceClient

    s = load_settings()
    if not s.binance_api_key:
        raise RuntimeError("no testnet creds — cannot pull funding income")

    a = AuthenticatedBinanceClient(
        api_key=s.binance_api_key, api_secret=s.binance_api_secret, base_url=s.auth_base_url
    )

    # paginate ALL FUNDING_FEE records since since_ms (the income API is single-page)
    recs_by_sym: dict[str, list[tuple[int, float]]] = defaultdict(list)
    cursor = since_ms if since_ms else 0
    while True:
        page = a.get_income(income_type="FUNDING_FEE", start_time=cursor or None, limit=1000)
        if not page:
            break
        for inc in page:
            t = int(inc.get("time", 0) or 0)
            amt = float(inc.get("income", 0) or 0)
            recs_by_sym[inc.get("symbol") or "(none)"].append((t, amt))
        if len(page) < 1000:
            break
        cursor = max(int(inc.get("time", 0) or 0) for inc in page) + 1
    if not recs_by_sym:
        return []

    out: list[tuple[int, str, float, float]] = []
    for sym, recs in recs_by_sym.items():
        base_start = min(t for t, _ in recs) - 2 * 86400_000
        prod = _funding_history(PROD_BASE, sym, base_start)
        test = _funding_history(TEST_BASE, sym, base_start)
        pt = sorted(prod)
        tt = sorted(test)
        for t, inc in recs:
            rt = _match(tt, test, t)
            if rt is None or rt == 0:
                continue  # can't rescale without the testnet rate that produced it
            rp = _match(pt, prod, t)
            real = inc * (rp / rt) if rp is not None else 0.0  # prod has no settlement here -> 0
            out.append((t, sym, inc, real))
    out.sort()
    return out


def main() -> None:
    argv = sys.argv[1:]
    since = None
    if "--since" in argv:
        since = calendar.timegm(time.strptime(argv[argv.index("--since") + 1], "%Y-%m-%d")) * 1000

    settlements = repriced_funding(since_ms=since)
    if not settlements:
        print("FUNDING_REAL: no FUNDING_FEE settlements (need testnet creds + funding history)")
        return

    test_total = sum(tc for _, _, tc, _ in settlements)
    real_total = sum(pc for _, _, _, pc in settlements)
    test_by_coin: dict[str, float] = defaultdict(float)
    real_by_coin: dict[str, float] = defaultdict(float)
    for _, sym, tc, pc in settlements:
        test_by_coin[sym] += tc
        real_by_coin[sym] += pc

    span_recs = [t for t, *_ in settlements]
    span_d = max((max(span_recs) - min(span_recs)) / 86400000, 1e-9)

    print(f"FUNDING RE-PRICED at PRODUCTION rates  ({len(span_recs)} settlements, {span_d:.1f}d)")
    print(
        f"  testnet-charged funding: ${test_total:+,.2f} ({test_total / span_d:+.2f}/d) [artifact]"
    )
    print(
        f"  production-real funding: ${real_total:+,.2f} ({real_total / span_d:+.2f}/d) [realistic]"
    )
    print(f"  testnet overstates cost by ${test_total - real_total:+,.2f}")
    print("  per-coin (testnet -> production):")
    for sym in sorted(test_by_coin, key=lambda k: test_by_coin[k])[:10]:
        print(
            f"    {sym.replace('USDT', ''):<10} testnet {test_by_coin[sym]:+8.2f}  ->  "
            f"production {real_by_coin.get(sym, 0.0):+8.2f}"
        )

    # forward run-rate: current live positions * current production funding rate
    from crypto_trade.config import load_settings
    from crypto_trade.live.auth_client import AuthenticatedBinanceClient

    s = load_settings()
    if not s.binance_api_key:
        return
    a = AuthenticatedBinanceClient(
        api_key=s.binance_api_key, api_secret=s.binance_api_secret, base_url=s.auth_base_url
    )
    try:
        pos = [p for p in a.get_positions() if float(p.get("positionAmt", 0) or 0) != 0]
        prem = httpx.get(f"{PROD_BASE}/fapi/v1/premiumIndex", timeout=20).json()
        fr = {x["symbol"]: float(x["lastFundingRate"]) for x in prem}
        # funding paid per settlement = -signed_notional * rate; summed over the book
        per_settle = 0.0
        for p in pos:
            amt = float(p["positionAmt"])
            mk = float(p.get("markPrice", 0) or 0)
            rate = fr.get(p["symbol"])
            if rate is None:
                continue
            per_settle += -(amt * mk) * rate
        print(
            f"  FORWARD run-rate (current book x current prod rate): "
            f"${per_settle:+.3f}/settlement  (~${per_settle * 3:+.2f}/day at 8h cadence)"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  (forward run-rate skipped: {repr(exc)[:50]})")


if __name__ == "__main__":
    main()
