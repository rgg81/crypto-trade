"""V9 organizer CLI; install the source guard before loading commands."""

from crypto_trade.tournament.v9 import loadguard as _loadguard  # noqa: F401

from .organizer import main

if __name__ == "__main__":
    raise SystemExit(main())
