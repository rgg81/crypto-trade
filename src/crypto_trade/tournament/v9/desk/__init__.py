"""Top-40 V9 paper desks: the forward store, the live append, the delisting watch (spec §10).

The data (Task 35): ``forward_store`` (R-FORWARD-STORE), ``live_append`` (the hourly append, with
``append_funding`` and ``append_universe``), ``delist_watch`` and ``notices_log`` (the delisting
detector), ``common``.

The desks (Task 34), the backtest engine run forward with a 2 h watermark:

* ``engine`` -- ``tick`` (one hourly step of one desk), ``deploy``, the catch-up bridge loader
  and the watchdog's status file.
* ``paper`` -- what a desk is on disk, and the replays its tick and its parity share.
* ``parity`` -- one definition of "does the desk still agree with the backtest": path parity
  (every tick) and decision parity (daily).
* ``ledger`` -- a row is written once and never revised.
* ``manifest`` -- one definition of what a deployed desk *is*, its weights and binding included,
  and the desk's error classes with their exit codes.

Nothing in this package has a signed client or an order path: the desks are paper by construction,
not by configuration.
"""
