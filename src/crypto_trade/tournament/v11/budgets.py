"""One V11 clock and ticket ledger, with development-only diagnostic checkpoints."""

from __future__ import annotations

from crypto_trade.tournament.v9.budgets import BudgetExceeded
from crypto_trade.tournament.v10.budgets import ResearchLedger as SharedLedger

from .paths import private_root
from .plan import sha256
from .policy import ENGINE_POLICY


class ResearchLedger(SharedLedger):
    edition = "top40-v11"
    path_guard = staticmethod(private_root)
    engine_policy = ENGINE_POLICY

    @staticmethod
    def owned_artifact(entry, *, synthetic=False):
        from .release import artifact

        return artifact(entry, synthetic=synthetic)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with self.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS diagnostic_checkpoints("
                "team TEXT NOT NULL, round INTEGER NOT NULL, main TEXT NOT NULL, "
                "PRIMARY KEY(team,round))"
            )

    def checkpoint_main(self, team, number, identity):
        with self.transaction() as db:
            row = self._row(db, team, number)
            self._research(db, row)
            ticket = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if (
                ticket is None
                or ticket["kind"] not in ("main", "baseline")
                or ticket["status"] not in ("complete", "cached")
            ):
                raise BudgetExceeded("a checkpoint requires this round's completed candidate")
            old = db.execute(
                "SELECT main FROM diagnostic_checkpoints WHERE team=? AND round=?",
                (team, number),
            ).fetchone()
            if old is not None and old[0] != identity:
                raise BudgetExceeded("finish the existing diagnostic checkpoint first")
            db.execute(
                "INSERT OR IGNORE INTO diagnostic_checkpoints VALUES(?,?,?)",
                (team, number, identity),
            )

    def finish_checkpoint(self, team, number, identity):
        with self.transaction() as db:
            if db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone():
                raise BudgetExceeded("unfinished diagnostics require reconciliation")
            db.execute(
                "DELETE FROM diagnostic_checkpoints WHERE team=? AND round=? AND main=?",
                (team, number, identity),
            )

    def diagnostic_main(self, team, number):
        with self.transaction() as db:
            row = self._row(db, team, number)
            checkpoint = db.execute(
                "SELECT main FROM diagnostic_checkpoints WHERE team=? AND round=?",
                (team, number),
            ).fetchone()
            return (
                row["main"]
                if row["main"] is not None
                else (checkpoint[0] if checkpoint is not None else None)
            )

    def begin_configuration(self, team, number, identity, kind):
        sha256(identity)
        if kind not in ("baseline", "main", "robustness", "ablation"):
            raise ValueError("unknown evaluation category")
        with self.transaction() as db:
            row = self._row(db, team, number)
            if (
                row["closed"]
                or db.execute("SELECT 1 FROM metadata WHERE key='research_closed'").fetchone()
            ):
                raise BudgetExceeded("research and diagnostics are frozen")
            if kind in ("baseline", "main"):
                self._research(db, row)
                if db.execute(
                    "SELECT 1 FROM diagnostic_checkpoints WHERE team=? AND round=?",
                    (team, number),
                ).fetchone():
                    raise BudgetExceeded("finish the diagnostic checkpoint before revising")
            elif (
                row["main"] is None
                and db.execute(
                    "SELECT 1 FROM diagnostic_checkpoints WHERE team=? AND round=?",
                    (team, number),
                ).fetchone()
                is None
            ):
                raise BudgetExceeded("diagnostics require an immutable checkpoint or final main")
            old = db.execute(
                "SELECT * FROM tickets WHERE team=? AND round=? AND identity=?",
                (team, number, identity),
            ).fetchone()
            if old is not None:
                if old["status"] not in ("complete", "cached"):
                    raise BudgetExceeded("unfinished or failed evaluation needs reconciliation")
                return dict(old)
            prior = db.execute(
                "SELECT result_sha256 FROM tickets WHERE team=? AND identity=? "
                "AND status IN ('complete','cached')",
                (team, identity),
            ).fetchone()
            total = db.execute(
                "SELECT count(DISTINCT identity) FROM tickets WHERE team=?", (team,)
            ).fetchone()[0]
            if prior is None and total + 1 + (6 if kind in ("baseline", "main") else 0) > (
                self.limits.configurations
            ):
                raise BudgetExceeded("24-ticket budget must retain six final diagnostic tickets")
            if (
                db.execute(
                    "SELECT 1 FROM rounds WHERE running IS NOT NULL AND (team!=? OR number!=?)",
                    (team, number),
                ).fetchone()
                or db.execute("SELECT 1 FROM tickets WHERE status='begun'").fetchone()
            ):
                raise BudgetExceeded("the single CPU evaluation slot is occupied")
            status, result = ("cached", prior[0]) if prior else ("begun", None)
            db.execute(
                "INSERT INTO tickets VALUES(?,?,?,?,?,?)",
                (team, number, identity, kind, status, result),
            )
            return dict(identity=identity, kind=kind, status=status, result_sha256=result)

    def selection_info(self, team, number):
        return None

    def selection_version(self, team, number):
        return 0

    def grant_selection(self, *args, **kwargs):
        raise PermissionError("V11 checkpoints are declared before research, never recovery grants")

    def authorize_selection(self, *args, **kwargs):
        raise PermissionError("V11 does not reopen completed research")
