"""Temporary-root state checks; no production observations or provider calls."""

import dataclasses
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.tournament.v10.test_execution_layer import prepared_file

from crypto_trade.tournament.v9.artifacts import atomic_json, digest
from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v10 import checkpoints
from crypto_trade.tournament.v10.budgets import ResearchLedger
from crypto_trade.tournament.v10.inner import RoundService, _change
from crypto_trade.tournament.v10.native_ledger import NativeLedger
from crypto_trade.tournament.v10.paths import private_root
from crypto_trade.tournament.v10.policy import OuterPolicy, ResearchLimits, policy_identity
from crypto_trade.tournament.v10.release import load_release
from crypto_trade.tournament.v10.service import OrganizerService, file_entry


class SelectionCheckpointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="v10-selection-test-")
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)

        def interval(start, end):
            return dict(start=start + "T00:00:00Z", end=end + "T00:00:00Z")

        proposal = dict(
            schema="top40-v10-plan-v1",
            market="binance-usdm",
            calendar_rule="Organizer-only synthetic fixture",
            data_sha256="a" * 64,
            training=interval("2020-01-06", "2020-02-03"),
            inner=interval("2020-02-10", "2020-03-09"),
            outer=[interval("2020-03-16", "2020-03-30"), interval("2020-03-30", "2020-04-13")],
            final=interval("2020-04-20", "2020-05-18"),
            outcome_horizon_days=7,
            research_rounds=2,
            exposures=[],
        )
        self.release_path = prepared_file(self.temp, proposal)
        value = json.loads(self.release_path.read_bytes())
        self.limits = ResearchLimits(rounds=2, active_seconds=7200, configurations=24)
        value.update(
            research=dataclasses.asdict(self.limits),
            policy=policy_identity(self.limits, OuterPolicy(**value["outer_policy"])),
        )
        atomic_json(self.release_path, value)
        self.release = load_release(self.release_path)
        self.core = ResearchLedger(
            self.release.root,
            limits=self.limits,
            binding=dict(release=self.release.identity, implementation=self.release.implementation),
            synthetic=True,
            now=lambda: 10000,
        )
        NativeLedger(self.core, 2)
        self.configuration = dict(a=10, b=10, c=10, d=10, e=True, f=True)
        self.registration = dict(
            hypothesis="Fixture mechanism",
            falsifier="Fixture loss",
            robustness=[dict(parameter=k, relative=0.2) for k in "abcd"],
            ablations=[dict(parameter=k, value=False) for k in "ef"],
        )
        self.source = b"# organizer-only synthetic source\n"
        self.source_sha = hashlib.sha256(self.source).hexdigest()
        self.bundle = "b" * 64
        source = self.release.root / "bundles" / self.bundle / "strategy.py"
        source.parent.mkdir(parents=True)
        source.write_bytes(self.source)
        self.original = self.report(self.configuration)
        self.alternative = self.report(self.configuration | dict(a=20))
        self.diagnostics = [
            self.report(_change(self.configuration, rule))
            for rule in self.registration["robustness"] + self.registration["ablations"]
        ]
        with self.core.transaction() as db:
            for team in self.core.teams:
                for number in (1, 2):
                    db.execute(
                        "INSERT INTO rounds VALUES(?,?,600,NULL,?,1,10000)",
                        (
                            team,
                            number,
                            self.original["identity"]
                            if team == "team-01" and number == 2
                            else None,
                        ),
                    )
            db.execute(
                "INSERT INTO registrations VALUES('team-01',2,?)", (json.dumps(self.registration),)
            )
            db.execute("INSERT INTO credits VALUES('credit','team-01',2,60,'fixture')")
            db.execute("INSERT INTO requests VALUES('settled','team-01',1,1000,500,'settled')")
            for i in range(8):
                db.execute(
                    "INSERT INTO tickets VALUES('team-01',1,?,'main','failed',NULL)",
                    (digest(dict(fixture=i)),),
                )
            for result, kind in [
                (self.original, "main"),
                (self.alternative, "main"),
                *[
                    (r, "robustness" if i < 4 else "ablation")
                    for i, r in enumerate(self.diagnostics)
                ],
            ]:
                db.execute(
                    "INSERT INTO tickets VALUES('team-01',2,?,?, 'complete',?)",
                    (result["identity"], kind, file_entry(self.result_path(result))["sha256"]),
                )
        self.original_root = self.release.root / "inner/rounds/2"
        self.specs = {}
        for team in self.core.teams:
            stage = self.temp / "stages" / team
            (stage / "lane").mkdir(parents=True)
            self.specs[team] = SimpleNamespace(stage=stage, team=team)
            state = dict(
                team=team,
                status="withdrawn_inner" if team == "team-01" else "no_completed_main",
                role="researcher",
                sessions={"researcher": "original-native-uuid"},
                resumed=["researcher"],
                attempts=1,
                message="old task",
            )
            if team == "team-01":
                checks = dict(
                    schema="top40-v10-frozen-checks-v1",
                    binding=dict(main=self.original["identity"], release=self.release.identity),
                    eligible_for_outer=False,
                    robustness_passed=False,
                    integrity_passed=False,
                    artifacts=[],
                    diagnostics=[r["identity"] for r in self.diagnostics],
                    classification="synthetic",
                )
                checks["result_identity"] = digest(checks)
                state["checks"] = checks
                atomic_json(self.original_root / "frozen" / team / "checks.json", checks)
            atomic_json(self.original_root / "sessions" / (team + ".json"), state)
        atomic_json(
            self.release.root / "stages-2.json",
            dict(
                release=self.release.identity,
                round=2,
                stages={t: dict(stage=str(s.stage)) for t, s in self.specs.items()},
            ),
        )
        request = self.temp / "authorization.json"
        atomic_json(
            request, dict(user_launch_authorized=True, user_words="go ahead; be autonomous")
        )
        activation = self.temp / "activation.json"
        atomic_json(activation, dict(request=file_entry(request)))
        self.activation = file_entry(activation)
        organizer = SimpleNamespace(
            root=self.release.root,
            release=self.release,
            ledger=self.core,
            _path=lambda *parts: private_root(self.release.root.joinpath(*parts), synthetic=True),
        )
        self.service = SimpleNamespace(
            number=2,
            checkpoint=1,
            organizer=organizer,
            root=self.original_root / "selection-1",
            synthetic=True,
        )
        self.service.root.mkdir()

    def result_path(self, result):
        return self.release.root / "inner/results" / (result["identity"] + ".json")

    def report(self, configuration):
        identity = OrganizerService._identity(
            SimpleNamespace(release=self.release), "team-01", self.source_sha, configuration
        )
        result = dict(
            report_schema="fixture",
            identity=identity,
            team="team-01",
            release=self.release.identity,
            status="development_pass",
            source_sha256=self.source_sha,
            bundle=self.bundle,
            configuration=configuration,
            artifacts=[file_entry(self.release.root / "bundles" / self.bundle / "strategy.py")],
        )
        atomic_json(self.result_path(result), result)
        return result

    def prepare(self):
        checkpoints.prepare(
            self.service, self.specs, self.activation, file_entry(self.release_path)
        )

    def rows(self, table):
        with self.core.transaction() as db:
            return [dict(r) for r in db.execute("SELECT * FROM " + table + " ORDER BY rowid")]

    def test_grant_preserves_time_usage_history_and_native_session(self):
        before = {
            t: self.rows(t)
            for t in (
                "rounds",
                "tickets",
                "requests",
                "credits",
                "handoffs",
                "actor_rounds",
                "registrations",
            )
        }
        frozen = (self.original_root / "frozen/team-01/checks.json").read_bytes()
        self.prepare()
        after = {t: self.rows(t) for t in before}
        for name in before:
            if name != "rounds":
                self.assertEqual(before[name], after[name])
        expected = before["rounds"]
        for r in expected:
            if r["team"] == "team-01" and r["number"] == 2:
                r.update(main=None, closed=0)
        self.assertEqual(expected, after["rounds"])
        self.assertEqual(frozen, (self.original_root / "frozen/team-01/checks.json").read_bytes())
        state = json.loads((self.service.root / "sessions/team-01.json").read_bytes())
        self.assertEqual(state["sessions"], {"researcher": "original-native-uuid"})
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["status"], "organizer_recovery_required")
        feedback = json.loads(
            (self.specs["team-01"].stage / "lane/selection-review/feedback.json").read_bytes()
        )
        self.assertEqual(feedback["choices"][0]["identity"], self.alternative["identity"])
        self.assertNotIn(str(self.release.root), json.dumps(feedback))
        self.assertEqual(
            self.core.selection_info("team-01", 2)["allowed_mains"], [self.alternative["identity"]]
        )
        self.prepare()  # The exact grant and historical snapshots are idempotent.
        self.assertEqual(after["tickets"], self.rows("tickets"))

    def test_new_trials_and_diagnostic_promotion_are_refused(self):
        self.prepare()
        self.core.start("team-01", 2)
        with self.assertRaises(BudgetExceeded):
            self.core.begin_configuration("team-01", 2, "f" * 64, "main")
        with self.assertRaises(BudgetExceeded):
            self.core.freeze_main("team-01", 2, self.diagnostics[0]["identity"])
        self.core.freeze_main("team-01", 2, self.alternative["identity"])
        self.assertEqual(self.core.selection_version("team-01", 2), 1)
        with self.assertRaises(BudgetExceeded):
            self.core.freeze_main("team-01", 2, self.original["identity"])

    def test_diagnostic_cycle_keeps_global_ticket_ceiling(self):
        self.prepare()
        self.core.freeze_main("team-01", 2, self.alternative["identity"])
        for index in range(6):
            ident = digest(dict(selection=index))
            kind = "robustness" if index < 4 else "ablation"
            self.core.begin_configuration("team-01", 2, ident, kind)
            self.core.finish_configuration("team-01", 2, ident, status="failed")
        with self.assertRaises(BudgetExceeded):
            self.core.begin_configuration("team-01", 2, "f" * 64, "robustness")
        self.assertEqual(len(self.rows("tickets")), 22)

    def test_original_main_fallback_remains_original_version(self):
        self.prepare()
        self.core.freeze_main("team-01", 2, self.original["identity"])
        self.assertEqual(self.core.selection_version("team-01", 2), 0)

    def test_complete_checks_must_fit_remaining_tickets(self):
        with self.core.transaction() as db:
            for i in range(3):
                db.execute(
                    "INSERT INTO tickets VALUES('team-01',1,?,'main','failed',NULL)",
                    (digest(dict(extra=i)),),
                )
        self.prepare()
        self.assertIsNone(self.core.selection_info("team-01", 2))

    def test_field_must_finish_before_any_grant(self):
        with self.core.transaction() as db:
            db.execute("UPDATE rounds SET closed=0 WHERE team='team-08' AND number=2")
        with self.assertRaises(BudgetExceeded):
            self.prepare()
        self.assertFalse((self.service.root / "decision.json").exists())

    def test_future_freeze_prevents_review(self):
        atomic_json(self.release.root / "outer-batch.json", {})
        with self.assertRaises(BudgetExceeded):
            self.prepare()

    def test_unresolved_usage_stays_reserved_and_prevents_review(self):
        with self.core.transaction() as db:
            db.execute("INSERT INTO requests VALUES('unknown','team-01',2,95931,NULL,'unknown')")
        before = self.rows("requests")
        with self.assertRaises(BudgetExceeded):
            self.prepare()
        self.assertEqual(before, self.rows("requests"))

    def test_exhausted_time_does_not_receive_another_hour(self):
        with self.core.transaction() as db:
            db.execute("UPDATE rounds SET seconds=3660 WHERE team='team-01' AND number=2")
        self.prepare()
        self.assertIsNone(self.core.selection_info("team-01", 2))

    def test_passed_candidate_is_not_reopened(self):
        path = self.original_root / "sessions/team-01.json"
        state = json.loads(path.read_bytes())
        state["checks"]["eligible_for_outer"] = True
        atomic_json(path, state)
        self.prepare()
        self.assertIsNone(self.core.selection_info("team-01", 2))

    def test_mutated_source_is_refused_before_grant(self):
        (self.release.root / "bundles" / self.bundle / "strategy.py").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertIsNone(self.core.selection_info("team-01", 2))

    def test_existing_diagnostic_cache_allows_exact_24_ticket_fit(self):
        cached = self.report(
            _change(self.alternative["configuration"], self.registration["robustness"][0])
        )
        with self.core.transaction() as db:
            for i in range(2):
                db.execute(
                    "INSERT INTO tickets VALUES('team-01',1,?,'main','failed',NULL)",
                    (digest(dict(extra=i)),),
                )
            db.execute(
                "INSERT INTO tickets VALUES('team-01',2,?,'main','complete',?)",
                (cached["identity"], file_entry(self.result_path(cached))["sha256"]),
            )
        self.prepare()
        self.assertEqual(len(self.rows("tickets")), 19)
        self.assertIn(
            self.alternative["identity"], self.core.selection_info("team-01", 2)["allowed_mains"]
        )
        self.core.freeze_main("team-01", 2, self.alternative["identity"])
        for i, rule in enumerate(self.registration["robustness"] + self.registration["ablations"]):
            chosen = self.report(_change(self.alternative["configuration"], rule))
            ticket = self.core.begin_configuration(
                "team-01", 2, chosen["identity"], "robustness" if i < 4 else "ablation"
            )
            if ticket["status"] == "begun":
                self.core.finish_configuration(
                    "team-01",
                    2,
                    chosen["identity"],
                    status="complete",
                    result_sha256=file_entry(self.result_path(chosen))["sha256"],
                )
        self.assertEqual(len(self.rows("tickets")), 24)
        with self.assertRaises(BudgetExceeded):
            self.core.begin_configuration("team-01", 2, "f" * 64, "robustness")

    def test_versioned_roots_and_original_main_fallback(self):
        self.prepare()
        organizer = self.service.organizer
        organizer._current = lambda: None
        organizer.worker = None
        host = RoundService(organizer, 2, checkpoint=1)
        self.assertEqual(host.root, self.service.root)
        retained = []
        organizer.retain_candidate = lambda *args, **kwargs: retained.append(kwargs["checkpoint"])
        original_checks = json.loads(
            (self.original_root / "frozen/team-01/checks.json").read_bytes()
        )
        organizer.for_round = lambda number: SimpleNamespace(
            freeze_and_check=lambda team, identity: original_checks
        )
        self.assertEqual(
            host.freeze_and_check("team-01", self.original["identity"]), original_checks
        )
        self.assertEqual(retained, [0])
        self.assertEqual(self.core.selection_version("team-01", 2), 0)
        self.assertEqual(self.rows("rounds")[1]["main"], self.original["identity"])

    def test_grant_cannot_be_changed_or_used_to_reopen_twice(self):
        self.prepare()
        path = self.service.root / "grants/team-01.json"
        evidence = file_entry(path)
        self.core.freeze_main("team-01", 2, self.alternative["identity"])
        self.core.close_round("team-01", 2)
        self.core.open_selection_checkpoint("team-01", 2, evidence=evidence)
        self.assertEqual(self.rows("rounds")[1]["closed"], 1)
        proof = json.loads(path.read_bytes())
        proof["allowed_mains"] = [self.diagnostics[0]["identity"]]
        changed = self.service.root / "changed-proof.json"
        atomic_json(changed, proof)
        with self.assertRaises(ValueError):
            self.core.open_selection_checkpoint("team-01", 2, evidence=file_entry(changed))
