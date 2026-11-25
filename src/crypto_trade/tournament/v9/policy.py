"""Top-40 V9 typed policy: the single home of every tournament number (spec §2, §4-§10)."""

from __future__ import annotations

import dataclasses
import hashlib
import json


@dataclasses.dataclass(frozen=True)
class Windows:
    # Bound only by an explicit WindowPlan, never inherited calendar dates.
    warmup_start: str = ""
    first_monday: str = ""
    is_start: str = ""
    holdout_start: str = ""
    catchup_start: str = ""
    is_fold_starts: tuple[str, ...] = ()
    holdout_fold_starts: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class UniverseRule:
    size: int = 40
    trailing_days: int = 90
    minimum_history_days: int = 90
    persistence_rank: int = 60
    persistence_window_weeks: int = 10
    persistence_minimum_weeks: int = 8
    minimum_completeness: float = 0.95
    candidate_pool_rank: int = 80  # acquisition margin (Task 3)


@dataclasses.dataclass(frozen=True)
class BookLimits:  # mirrored by sdk.api.BookLimits (Task 2)
    min_positions: int = 0
    max_positions: int = 20
    min_abs_weight: float = 0.0
    max_abs_weight: float = 0.30
    gross: float = 1.0
    gross_tolerance: float = 1e-9
    min_stop: float = 0.02
    max_stop: float = 0.30


@dataclasses.dataclass(frozen=True)
class Costs:
    fee_bps: float = 5.0
    slippage_bps: float = 2.5
    stop_extra_bps: float = 5.0
    delisting_extra_bps: float = 25.0
    cost_multipliers: tuple[float, ...] = (1.0, 2.0)
    participation: float = 0.001
    participation_lookback_hours: int = 24
    dust_fraction: float = 1e-9
    initial_equity: float = 100_000.0


@dataclasses.dataclass(frozen=True)
class Lifecycle:
    delisting_latency_minutes: int = 5
    no_notice_lookback_days: int = 7
    paper_watermark_hours: int = 2
    execution_delay_hours: int = 3  # Monday cutoff + watermark + computation allowance
    oi_available_lag_minutes: int = 10
    perpetual_delivery_placeholder_ms: int = 4133404800000
    termination_gap_days: int = 7  # traded-bar silence that makes a termination (Task 7)
    match_tolerance_hours: int = 2  # |settlement - end of the last traded bar| of a match (Task 7)
    # The 1m event windows of a delisting notice (Task 11; POLICY batch): each window runs this long
    # from the announcement's floor hour, for a symbol that was a member in any of the
    # event_recent_weeks Mondays at or before the announcement.
    event_window_hours: int = 24
    event_recent_weeks: int = 5


@dataclasses.dataclass(frozen=True)
class StrategyRuntime:
    cpu_seconds_per_decision: float = 120.0
    wall_seconds_per_decision: float = 600.0
    max_invalid_week_fraction: float = 0.05
    run_seed: int = 7
    max_rows_per_request: int = 2_000_000
    max_memory_mb: int = 8192  # RLIMIT_AS of a strategy worker (R-WORKER-MEMORY)
    memory_margin_mb: int = 64  # dying or overrunning this close to the cap is memory
    stderr_cap_bytes: int = 1_048_576  # a worker's stderr kept per start; the rest dropped
    # R-FIXED-LOOKBACK: how far back a request may reach; within it, answers have a fixed shape
    max_lookback_hours: int = 17_520  # bars and OI: two years of hours
    max_lookback_days: int = 730  # funding
    max_lookback_weeks: int = 104  # membership history
    notices_window_weeks: int = 104  # ctx.notices(): announced in the last 104 weeks


@dataclasses.dataclass(frozen=True)
class Scoring:
    rank_cost_multiplier: float = 2.0
    fold_cost_multiplier: float = 1.0
    is_min_positive_folds: int = 4
    holdout_min_positive_folds: int = 3
    sharpe_decimals: int = 3
    annualisation_days: int = 365
    finalists: int = 4
    desks: int = 2
    # Annualised Sharpe std across a team's trials, for the IS DSR (R-DSR-INPUTS): a disclosed
    # default, never a team-asserted number.
    dsr_trial_dispersion: float = 0.5
    # The scorecard's bootstrap Sharpe CI (spec §9: reported, never ranked; Task 31): a
    # Politis-Romano stationary bootstrap of the daily returns, two-sided at bootstrap_ci.
    bootstrap_samples: int = 5000
    bootstrap_block_days: float = 14.0
    bootstrap_seed: int = 20261026
    bootstrap_ci: float = 0.95
    # The holdout packet's IS-versus-holdout divergence flag (Task 32; R-HINDSIGHT-RESIDUAL): a
    # finalist whose holdout 2x Sharpe exceeds its IS 2x Sharpe by more than this is flagged for
    # the user. Shown, never ranked or vetoed: a disclosed default, not a calibrated number.
    divergence_sharpe: float = 1.0


@dataclasses.dataclass(frozen=True)
class Similarity:
    cosine_threshold: float = 0.600
    residual_correlation_threshold: float = 0.850
    residual_cosine_floor: float = 0.30
    # SHA-256 of a fresh V9 tournament/top40-v9/calibration/receipt.json.
    # Historical percentiles do not establish either V9 threshold.
    calibration_receipt: str = ""  # Unbound in the clean V9 baseline; fresh evidence is required.
    # The reference book the residual correlation is net of (Task 31): the all-minimum long book,
    # the broadest of the two (references.REFERENCES).
    residual_reference: str = "ref-long-top20"
    # Spec §8.3 and its calibration before A1 (Task 37, calibration.py): each threshold above is
    # max(its spec value, the null_percentile-th percentile over the pairs of null_fixtures
    # independent seeded rank-rule strategies on the IS mount, rounded up to threshold_decimals).
    cosine_spec: float = 0.60
    residual_correlation_spec: float = 0.85
    null_fixtures: int = 40
    null_percentile: float = 99.0
    null_seed: int = 20261006
    threshold_decimals: int = 3


@dataclasses.dataclass(frozen=True)
class Budget:
    research_hours_per_round: float = 1.0
    thesis_minutes: int = 30
    rethesis_minutes: int = 20
    max_rethesis_loops: int = 2
    rounds: int = 1
    # R-TEAM-CPUS, the user on 2026-10-04: "We will limit two cpus. Don't need to start more than
    # two teams in parellel" (sic). Two teams at a time; their CPUs are host.team_cpu_sets.
    concurrency: int = 2
    warning_minutes: tuple[int, ...] = (30, 15, 5)
    kill_grace_seconds: int = 120
    early_end_minimum_minutes: int = 10
    idle_resumes_close: int = 6
    harvest_interval_seconds: int = 30
    organizer_bug_credit_minutes: int = 15
    public_max_age_seconds: int = 120  # budget.json older than this is stale (4 x harvest interval)
    grace_incident_seconds: int = 10  # an overrun past the kill grace by more is an incident


@dataclasses.dataclass(frozen=True)
class Agents:
    model: str = "gpt-6.1-sol"
    researcher_effort: str = "max"
    engineer_effort: str = "max"
    organizer_effort: str = "max"
    cli_version: str = "0.163.0"
    # Actual 0.163.0 inventory with the explicit disabled-feature set, including Code Mode's
    # nested tool declarations. The relay removes its two interactive RPC tools before inference.
    tool_inventory_sha256: str = ""
    # A no-tool organizer session (the critic, a collision reviewer; Task 31): its timeout, and
    # how many times an unparseable reply is journaled and the session run again.
    review_timeout_seconds: int = 1800
    review_attempts: int = 3


@dataclasses.dataclass(frozen=True)
class Taxonomy:
    families: tuple[tuple[str, str], ...] = (
        ("F01", "cross-sectional momentum"),
        ("F02", "trend / breakout"),
        ("F03", "reversal"),
        ("F04", "funding / carry"),
        ("F05", "basis / premium"),
        ("F06", "open interest"),
        ("F07", "taker flow"),
        ("F08", "volatility / risk"),
        ("F09", "liquidity / volume"),
        ("F10", "residual / stat-arb"),
        ("F11", "calendar (intraday / weekday patterns)"),
        ("F12", "regime-conditional"),
        ("F13", "ML multi-signal"),
        ("F14", "other"),
    )
    max_teams_per_family: int = 2
    jaccard_collision: float = 0.5
    jaccard_review_floor: float = 0.25
    mechanism_max_chars: int = 600


@dataclasses.dataclass(frozen=True)
class Invariance:  # the invariance suite (Task 19)
    window_mondays: int = 26  # the checked Mondays: the first IS fold
    cut_monday: int = 13  # future_append / corrupt_future cut at this Monday of the window
    corruption_range: tuple[float, ...] = (0.2, 5.0)  # x U[0.2, 5); store.CORRUPTION_RANGE
    corrupt_seed: int = 43
    pseudonym_seed: int = 42
    calendar_shift_days: tuple[int, ...] = (7, 364)  # shifts of the 26-Monday window
    full_shift_days: int = 1092  # shift of the full IS: 156 weeks, holdout_start - is_start
    magnitude_factor: float = 8.0  # prices x8, base volume and OI contracts /8: a power of two
    book_tolerance: float = 1e-9  # max |dw|, |dstop| of pseudonymise, magnitude, calendar shift
    perturb_sigma: float = 1e-6  # prices x (1 + N(0, sigma))
    perturb_seed: int = 44
    perturb_min_same_symbols: float = 0.95  # share of weeks with identical symbol sets
    perturb_max_mean_abs_weight: float = 0.01  # mean |dw| over each week's union of names
    perturb_max_mean_abs_stop: float = 0.002  # mean |dstop| over each week's common names


@dataclasses.dataclass(frozen=True)
class SourceReview:  # what a strategy's source may hold (Task 18; R-REVIEW-SOURCE-CAP)
    max_numeric_literals: int = 64  # numbers in one container literal (embedded data past it)
    max_decoded_bytes: int = 256  # a decoded payload: hex, base64 or a bytes literal
    max_fold_chars: int = 4096  # one constant-folded value; past it the assembly is embedded data
    max_fold_budget: int = 1_000_000  # characters folding may produce in one review
    max_source_chars: int = 262_144  # 256 KB: a longer source is not reviewed (fails closed)


@dataclasses.dataclass(frozen=True)
class Official:  # the official evaluator (Task 20)
    team_trial_quota: int = 12
    retained_source_bytes: int = 512 * 1024 * 1024
    ledger_bytes: int = 32 * 1024 * 1024
    service_workers: int = 2
    service_requests_per_second: float = 4.0
    service_request_quota: int = 32000
    service_byte_quota: int = 256 * 1024 * 1024
    # R-OFFICIAL-SECRET-START: a sealed pass starts S in [0, this] Mondays before the IS start, S
    # from the freeze salt; 64 is what the warm-up holds before 2021-04-05 (from 2020-01-13).
    secret_start_max_weeks: int = 64
    # R-SEALED-TWIN: the twin of a sealed pass runs on the generation shifted by k weeks,
    # k = twin_min_weeks + (salt-derived) mod twin_span_weeks, in [157, 260]: past the IS length.
    twin_min_weeks: int = 157
    twin_span_weeks: int = 104
    # R-INTEGRITY-COST-SCHEDULE (Task 31): a round whose median official wall time per decision
    # is above this is raised with the user at C1; checks are never cut to fit the clock.
    max_median_decision_seconds: float = 2.0


@dataclasses.dataclass(frozen=True)
class Host:  # the machine the tournament runs on (spec §7; preflight and spikes, Task 26)
    host_cpus: tuple[int, ...] = (0, 1, 2, 3, 4, 5)  # the host and the live V5, V6, CUP-50 desks
    # R-TWO-CPUS (user, 2026-10-04: "use only two cpus"): the organizer runs on CPUs 18 and 19
    # alone, and the organizer and every team jail together use at most organizer_max_cpus CPUs.
    organizer_cpus: tuple[int, ...] = (18, 19)
    organizer_max_cpus: int = 2
    # R-TEAM-CPUS, decided by the user on 2026-10-04: "We will limit two cpus. Don't need to start
    # more than two teams in parellel" (sic). One CPU set per concurrent team slot
    # (budget.concurrency of them); both share the organizer's two CPUs.
    team_cpu_sets: tuple[tuple[int, ...], ...] = ((18,), (19,))
    min_available_ram_gb: float = 8.0  # launches pause below it (spec §7)
    min_free_disk_gb: float = 50.0
    team_memory_max: str = "12G"  # a team jail's MemoryMax: one 8 GB worker plus the CLI
    team_cpu_quota: str = "100%"  # a team jail's CPUQuota: one SMT pair
    probe_timeout_seconds: float = 30.0  # one OS probe: systemd-run, bwrap and its sh
    healthz_timeout_seconds: float = 5.0  # the proxy's /healthz


@dataclasses.dataclass(frozen=True)
class Spikes:  # actual Codex and no-tool provider qualification S0-S8
    session_timeout_seconds: int = 900  # one spike session, start to exit
    rate_minutes: int = 45  # S5: budget.concurrency max-effort sessions side by side
    mid_tool_seconds: int = 10  # S6: a signal lands this long into a tool call
    signal_grace_seconds: int = 60  # S6: a signalled session's time to exit
    tool_sleep_seconds: int = 120  # S6: the tool call that gets signalled
    compaction_pct: int = 1  # Reserved compatibility field; S6 uses Codex's explicit compact RPC.
    inject_after_seconds: int = 5  # S7: the warning lands this long into the first tool call
    inject_sleep_seconds: int = 40  # S7: the tool call the warning lands in


@dataclasses.dataclass(frozen=True)
class Live:  # the paper desks' live data: the hourly append and the delisting watch (Task 35)
    # The fetch list is exchangeInfo, plus every symbol with a traded bar this recent, plus the
    # held symbols (V6's RECENT_DAYS: no contract silent this long ranks in a 90-day median).
    recent_traded_days: int = 120
    # R-EXCHANGEINFO-CONTENT-FRESHNESS: exchangeInfo's serverTime is recorded, never judged. Its
    # content is: the TRADING symbols against the live price ticker (its symbols, and the newest
    # price time). A mismatch on more than this many consecutive cycles is STALE-EXCHANGE-INFO.
    exchange_info_mismatch_cycles: int = 2
    # The nightly openInterestHist-vs-archive parity covers this many complete days.
    oi_parity_days: int = 7
    # A symbol that traded without a funding event for longer than this is a funding halt: an
    # incident, which never blocks the append.
    funding_halt_hours: int = 8
    # R-DETECTOR-HEALTH: a notices log whose newest completed detector cycle (exchangeInfo and the
    # ticker read, the content fresh) ended longer ago than this is stale: DETECTOR-STALE, an alert
    # for every live append (exit 4), a refusal for armed desks (exit 3, R-NOTICE-WRITTEN-AT).
    detector_stale_minutes: int = 30
    # R-DETECTOR-HEALTH: a CMS that has not listed all four catalogs for longer than this ends the
    # detector's completed cycles (the same DETECTOR-STALE state); shorter outages only alert.
    cms_outage_hours: int = 24
    # A deliveryDate first seen more than this long after it passed is history (a contract settled
    # long ago), not a move to alert on.
    delivery_history_days: int = 1


@dataclasses.dataclass(frozen=True)
class Paper:  # the forward paper desks (Task 34; spec §10)
    # Path parity: every published hourly and daily row, fill, funding charge, event and position
    # equals the batch replay of the published books to this relative tolerance.
    parity_tolerance: float = 1e-12
    # The hung-engine guard (V6 failure 11a): ``timeout -k 60 40m`` around the engine; the tick
    # os._exit()s by itself this many seconds before the outer timeout's TERM.
    tick_timeout_minutes: int = 40
    tick_kill_grace_seconds: int = 60
    # R-REPLAY-BUDGET (fix round 1): the Monday decision and the daily decision-parity proof are
    # their own jobs, each with its own budget per desk. Ticks never process an hour at or after a
    # Monday whose book is not published, and alert (DECISION-LATE) this many hours past t0 + 2 h.
    # A proof out of its budget is recorded UNVERIFIED with an alert; only BROKEN blocks ticks.
    # Provisional: Task 39's rehearsal measures the real cost.
    decision_timeout_minutes: int = 120
    decision_wait_alert_hours: int = 6
    proof_timeout_minutes: int = 180
    # R-TIMEOUT-SKIP (fix round 4): a replay that times out on a published-valid week is retried
    # this many times (never from the replay cache) before the verdict is UNVERIFIED; a desk whose
    # proofs stay UNVERIFIED this many consecutive days alerts. A published timeout week is final:
    # every replay skips it.
    flip_retries: int = 2
    unverified_alert_days: int = 3
    # R-FORWARD-TERMINATION (Task 36): the watchdog alerts on a held symbol whose last traded bar
    # ended more than this many hours before the forward store's horizon -- an early warning, days
    # before ``lifecycle.termination_gap_days`` of silence makes it a no-notice termination.
    held_silence_alert_hours: int = 24


@dataclasses.dataclass(frozen=True)
class Evidence:
    warmup_weeks: int = 52
    training_weeks: int = 104
    development_weeks: int = 52
    fold_weeks: int = 13
    holdout_weeks: int = 52
    catchup_weeks: int = 8
    prospective_checkpoint_weeks: int = 8
    prospective_qualification_weeks: int = 52
    minimum_gap_days: int = 7
    experiment_limit: int = 12
    input_output_tokens: int = 1_000_000
    main_versions: int = 5
    robustness_variants: int = 4
    ablations: int = 2
    perturbation: float = 0.20
    minimum_robustness_score_ratio: float = 0.75
    governor_drawdown: float = 0.15
    annual_turnover: float = 12.0
    annual_fill_cost_1x: float = 0.03
    annual_fill_cost_2x: float = 0.06
    ranking_drawdown_floor: float = 0.05
    ranking_decimals: int = 6
    field_error: float = 0.05
    bootstrap_seed: int = 20261026
    bootstrap_samples: int = 5000
    bootstrap_block_days: int = 14
    automatic_checks_after_freeze: bool = True
    research_access: str = "open_train_metered_development"
    evidence_mode: str = "historical_screening_then_forward"


@dataclasses.dataclass(frozen=True)
class Policy:
    edition: str = "top40-v9"
    evidence: Evidence = Evidence()
    teams: tuple[str, ...] = tuple(f"team-{i:02d}" for i in range(1, 9))
    data_scope: tuple[str, ...] = ("klines_1h", "funding", "open_interest")
    proxy_url: str = "http://127.0.0.1:8000"
    windows: Windows = Windows()
    universe: UniverseRule = UniverseRule()
    limits: BookLimits = BookLimits()
    costs: Costs = Costs()
    lifecycle: Lifecycle = Lifecycle()
    runtime: StrategyRuntime = StrategyRuntime()
    scoring: Scoring = Scoring()
    similarity: Similarity = Similarity()
    budget: Budget = Budget()
    agents: Agents = Agents()
    taxonomy: Taxonomy = Taxonomy()
    invariance: Invariance = Invariance()
    review: SourceReview = SourceReview()
    official: Official = Official()
    host: Host = Host()
    spikes: Spikes = Spikes()
    live: Live = Live()
    paper: Paper = Paper()


POLICY = Policy()


def policy_dict(policy: Policy = POLICY) -> dict:
    return dataclasses.asdict(policy)


def policy_sha256(policy: Policy = POLICY) -> str:
    body = json.dumps(policy_dict(policy), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()
