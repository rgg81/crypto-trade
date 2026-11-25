"""check-edition: the conformance gate before any paid work, on synthetic roots.

    python tools/check_edition_v16.py [--root DIR]

Runs the five parts (synthetic round, paper cycle with seam parity, append rehearsal, roster, report)
and exits 0 only when all pass. A green gate proves the edition's plumbing; it is not launch authority.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from crypto_trade.tournament.v16.conformance import check_edition  # noqa: E402


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None, help="fresh synthetic root (default: a new temp dir)")
    args = parser.parse_args(argv[1:])
    root = Path(args.root) if args.root else Path(tempfile.mkdtemp(prefix="check-edition-"))
    result = check_edition(root)
    print(json.dumps(result, indent=2, default=str))
    print(f"\ncheck-edition: {'GREEN' if result['passed'] else 'RED'}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))