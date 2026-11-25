"""Use the shared native accounting protocol with distinct V12 evaluation counts."""

from crypto_trade.tournament.v10.native_ledger import NativeLedger as SharedNativeLedger


class NativeLedger(SharedNativeLedger):
    def status(self, team):
        value = super().status(team)
        with self.transaction() as db:
            value["configurations_used"] = db.execute(
                "SELECT count(DISTINCT identity) FROM tickets WHERE team=?", (team,)
            ).fetchone()[0]
        value["model_calls_during_trading"] = False
        return value
