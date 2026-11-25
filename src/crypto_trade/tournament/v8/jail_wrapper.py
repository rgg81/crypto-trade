"""Start the jail's private model transport before execing the pinned Codex process."""

import os
import selectors
import subprocess
import sys


def main():
    if len(sys.argv) < 3:
        raise SystemExit("expected the copied Python and pinned CLI command")
    transport = subprocess.Popen(
        [sys.argv[1], "/opt/t8/transport.py"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE
    )
    selector = selectors.DefaultSelector()
    selector.register(transport.stdout, selectors.EVENT_READ)
    if not selector.select(10) or transport.stdout.readline() != b"T8-TRANSPORT-READY\n":
        transport.kill()
        transport.wait()
        raise SystemExit("the private model transport did not become ready")
    selector.close()
    transport.stdout.close()
    os.execv(sys.argv[2], sys.argv[2:])


if __name__ == "__main__":
    main()
