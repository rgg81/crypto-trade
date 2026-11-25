"""Importing this installs the import guard (:func:`loaded.install`; re-review N7). The organizer
CLIs import it first -- a plain ``import``, which sorts before every ``from`` import -- so every
later ``crypto_trade`` module is compiled from the bytes whose sha256 is recorded, never from a
``.pyc``. They check it took effect (:func:`check`) before doing anything."""

from __future__ import annotations

import sys

from crypto_trade.tournament.v9 import loaded

PACKAGE = "crypto_trade.tournament.v9"


class GuardError(RuntimeError):
    """A v9 module of this process was loaded without the import guard."""


loaded.install()


def check() -> None:
    """Refuse (:class:`GuardError`) when a v9 module of this process was loaded without the guard --
    imported before it -- so that what it runs is not what was recorded. The package itself and
    the guard's own two modules come first by necessity (a docstring, and the guard)."""

    own = {PACKAGE, loaded.__name__, __name__}
    missing = sorted(
        name
        for name, module in list(sys.modules.items())
        if name.startswith(PACKAGE + ".")
        and name not in own
        and getattr(module, "__file__", None)
        and name not in loaded.RECORDED
    )
    if missing:
        shown = ", ".join(name.rpartition(".")[2] for name in missing[:5])
        raise GuardError(
            f"{len(missing)} v9 modules ({shown}{', ...' if len(missing) > 5 else ''}) were "
            f"imported before the import guard: import {__name__} first"
        )


__all__ = ["GuardError", "check"]
