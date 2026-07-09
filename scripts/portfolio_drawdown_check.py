"""Drawdown / equity-curve tracking — live DD vs the backtest's -23%, from the logged equity curve.

Reads the equity snapshots `portfolio_digest.py` logs to data/portfolio_equity.csv and computes the
live drawdown. Reports TWO numbers because the testnet account is smaller than the strategy notional
base, so account DD is leverage-amplified vs the strategy DD:

  - ACCOUNT DD  = raw testnet equity vs its running peak (the real liquidation-relevant number —
    the testnet wallet genuinely experienced the testnet funding that settled into it).
  - STRATEGY-EQUIV DD = cumulative-PnL-as-fraction-of-NOTIONAL vs its peak — directly comparable to
    the baseline-v3 backtest maxDD of -23%. To make this a fair comparison, the testnet funding
    artifact is STRIPPED OUT and re-priced at production rates (the backtest charges production
    funding, so the live number must too — else ESPORTS' -3.75%/8h testnet cap would dwarf it).
    See scripts/portfolio_funding_real.py::repriced_funding.

Alerts on a BREACH: account DD beyond ALERT_ACCOUNT_DD, OR strategy-equiv DD worse than the backtest
-23% by a margin (live worse than ever backtested -> investigate). Prints `DD: OK | BREACH`.
The curve starts when digest logging began, so it tracks forward strategy performance — not the
earlier deploy/debug churn. Short window early on => mostly informational until days accumulate.
"""

from __future__ import annotations

import bisect
import csv
import os
import time

EQUITY_CSV = "data/portfolio_equity.csv"
NOTIONAL = 4_000.0            # strategy notional base (matches run_portfolio_testnet.py)
BACKTEST_MAXDD = 0.23         # baseline-v3 backtest maxDD (reference)
LEVERAGE = 1.0               # 1x — at 1x account DD ~= strategy DD (no amplification)
ALERT_ACCOUNT_DD = 0.20      # account DD from peak (informational under HANDS-OFF; never act)
ALERT_STRAT_MARGIN = 1.5     # strat-equiv DD worse than backtest x this => alert


def _funding_correction_curves(since_ms: int):
    """Cumulative (testnet, production) funding settled at-or-before each settlement time.

    Returns (settle_times, cum_testnet, cum_production) or None if the re-pricer is
    unavailable (no creds / network / no funding history). Caller falls back to raw.
    """
    from portfolio_funding_real import repriced_funding

    settlements = repriced_funding(since_ms=since_ms)
    if not settlements:
        return None
    settle_t = [s[0] for s in settlements]
    cum_t: list[float] = []
    cum_p: list[float] = []
    rt = rp = 0.0
    for _, _, tc, pc in settlements:
        rt += tc
        rp += pc
        cum_t.append(rt)
        cum_p.append(rp)
    return settle_t, cum_t, cum_p


def _funding_through(curves, ts_ms: int) -> tuple[float, float]:
    """Cumulative (testnet, production) funding settled at or before ts_ms."""
    settle_t, cum_t, cum_p = curves
    i = bisect.bisect_right(settle_t, ts_ms) - 1
    if i < 0:
        return 0.0, 0.0
    return cum_t[i], cum_p[i]


def main() -> None:
    if not os.path.exists(EQUITY_CSV):
        print("DD: OK (no equity curve yet)")
        return
    rows = list(csv.DictReader(open(EQUITY_CSV)))
    if len(rows) < 2:
        print(f"DD: OK (need >=2 snapshots, have {len(rows)})")
        return

    eq = [float(r["equity"]) for r in rows]
    ts = [int(r["ts_ms"]) for r in rows]
    t0, t1 = ts[0], ts[-1]
    hours = (t1 - t0) / 3_600_000

    # account DD: raw testnet equity vs its running peak
    peak = eq[0]
    acct_maxdd = 0.0
    for e in eq:
        peak = max(peak, e)
        acct_maxdd = max(acct_maxdd, (peak - e) / peak)
    acct_now_dd = (max(eq) - eq[-1]) / max(eq) if max(eq) > 0 else 0.0

    # strategy-equiv DD: cumulative PnL / NOTIONAL, with testnet funding RE-PRICED to production.
    # corrected_equity[t] = equity[t] - cum_testnet(t) + cum_prod(t)
    #   -> drift = realized + commission + PRODUCTION funding (apples-to-apples vs the backtest).
    funding_note = ""
    try:
        curves = _funding_correction_curves(since_ms=t0)
    except Exception as exc:  # noqa: BLE001
        curves = None
        reason = str(exc).strip().splitlines()[0][:50] or exc.__class__.__name__
        funding_note = f" [funding-correction UNAVAILABLE: {reason}; raw testnet funding]"

    if curves is None:
        corrected = eq  # fall back to raw testnet equity
        if not funding_note:
            funding_note = " [no funding history yet; raw testnet funding]"
        test_total = prod_total = 0.0
    else:
        corrected = []
        for i, e in enumerate(eq):
            ct, cp = _funding_through(curves, ts[i])
            corrected.append(e - ct + cp)
        # window totals (between first and last snapshot) for the printed magnitude
        ct0, cp0 = _funding_through(curves, ts[0])
        ct1, cp1 = _funding_through(curves, ts[-1])
        test_total = ct1 - ct0
        prod_total = cp1 - cp0
        funding_note = (
            f" [funding re-priced: testnet ${test_total:+,.0f} -> prod ${prod_total:+,.0f}]"
        )

    base = corrected[0]
    cum = [e - base for e in corrected]
    cpeak = cum[0]
    strat_maxdd = 0.0
    for c in cum:
        cpeak = max(cpeak, c)
        strat_maxdd = max(strat_maxdd, (cpeak - c) / NOTIONAL)
    cum_pnl = cum[-1]

    flags = []
    if acct_maxdd > ALERT_ACCOUNT_DD:
        flags.append(f"ACCOUNT DD {acct_maxdd * 100:.1f}% > {ALERT_ACCOUNT_DD * 100:.0f}%")
    if strat_maxdd > BACKTEST_MAXDD * ALERT_STRAT_MARGIN:
        flags.append(f"STRAT-EQUIV DD {strat_maxdd * 100:.1f}% >> backtest "
                     f"{BACKTEST_MAXDD * 100:.0f}%")

    status = "BREACH" if flags else "OK"
    dd_line = (
        f"DD: {status}  (account maxDD {acct_maxdd * 100:.1f}% / now {acct_now_dd * 100:.1f}%; "
        f"strat-equiv maxDD {strat_maxdd * 100:.1f}% (prod-funding) vs "
        f"backtest -{BACKTEST_MAXDD * 100:.0f}%; "
        f"cumPnL ${cum_pnl:+,.2f}; {len(eq)} snaps over {hours:.1f}h){funding_note}"
    )
    print(dd_line)
    for f in flags:
        print(f"  BREACH: {f}")
    print(f"  checked {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}")


if __name__ == "__main__":
    main()
