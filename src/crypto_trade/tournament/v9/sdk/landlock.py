"""Landlock: the worker shuts itself out of the filesystem and the network (R-WORKER-LANDLOCK).

Source review keeps a strategy away from file and network APIs by reading its code; Landlock
does it by construction. Before the worker imports the strategy -- with only the SDK and its own
modules loaded -- it calls ``restrict`` with the paths the code it may still import lives in. From
then on, for the worker and everything it starts:

- **files:** read and execute beneath those paths only, and no content write, create, remove,
  rename, link, truncate or device-ioctl right anywhere (every filesystem right the kernel's
  Landlock ABI knows is handled; only read, list and execute are ever granted). Descriptors
  opened before -- the protocol pipes, stderr, ``/dev/null`` -- keep working;
- **TCP** (ABI 4 and up): ``bind`` and ``connect`` are handled with no rule, so both are refused;
- **scoping** (ABI 6 and up): no connecting to abstract unix sockets made outside the worker, and
  no signals to processes outside it.

A strategy may not reach a file, the network or another process by any route; known
limitations of this confinement are recorded by the organizer.

The rights handled are those of the ABI the kernel reports, downgraded the way the kernel's
documentation shows, so an older kernel gets every restriction it can enforce. ``restrict``
never raises: when Landlock is missing, disabled, or blocked (a seccomp filter in an outer
sandbox), it returns ``"unavailable: <errno name>"`` and the worker runs on, unrestricted, saying
so in its ``up`` report.

The system calls are made through ``ctypes``. Their numbers are the same on every architecture
(Landlock came after the syscall tables were unified).
"""

# Organizer note: this module ships in the team kit as ``t9sdk.landlock``; it may import only the
# standard library, numpy, pandas and pyarrow, and other SDK modules relatively.

from __future__ import annotations

import ctypes
import errno
import os
from collections.abc import Iterable
from pathlib import Path

SYS_CREATE_RULESET = 444
SYS_ADD_RULE = 445
SYS_RESTRICT_SELF = 446
PR_SET_NO_NEW_PRIVS = 38
CREATE_RULESET_VERSION = 1 << 0
RULE_PATH_BENEATH = 1

FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REFER = 1 << 13  # ABI 2
FS_TRUNCATE = 1 << 14  # ABI 3
FS_IOCTL_DEV = 1 << 15  # ABI 5
FS_ALL = (1 << 16) - 1  # every filesystem right up to ABI 5 (ABI 6 and 7 add none)
NET_BIND_TCP = 1 << 0  # ABI 4
NET_CONNECT_TCP = 1 << 1  # ABI 4
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0  # ABI 6
SCOPE_SIGNAL = 1 << 1  # ABI 6

READ_DIRECTORY = FS_READ_FILE | FS_READ_DIR | FS_EXECUTE
READ_FILE = FS_READ_FILE | FS_EXECUTE  # a rule on a file may name file rights only


class _RulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def abi() -> int | str:
    """The Landlock ABI version this process may use, or ``"unavailable: <errno name>"``."""

    libc = _libc()
    if libc is None:
        return "unavailable: no libc"
    version = _syscall(libc, SYS_CREATE_RULESET, None, 0, CREATE_RULESET_VERSION)
    return version if version > 0 else _unavailable()


def restrict(readable: Iterable[Path]) -> int | str:
    """Confine this process (and anything it starts) to reading and executing beneath
    ``readable``, with no write right anywhere and no TCP; see the module docstring.

    Returns the ABI version now in force, or ``"unavailable: <errno name>"`` when nothing could be
    enforced. A path that does not exist grants nothing and is skipped. Never raises.
    """

    libc = _libc()
    if libc is None:
        return "unavailable: no libc"
    version = _syscall(libc, SYS_CREATE_RULESET, None, 0, CREATE_RULESET_VERSION)
    if version <= 0:
        return _unavailable()
    handled_fs = FS_ALL
    if version < 2:
        handled_fs &= ~FS_REFER
    if version < 3:
        handled_fs &= ~FS_TRUNCATE
    if version < 5:
        handled_fs &= ~FS_IOCTL_DEV
    handled_net = NET_BIND_TCP | NET_CONNECT_TCP if version >= 4 else 0
    scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if version >= 6 else 0
    attr = _RulesetAttr(handled_fs, handled_net, scoped)
    ruleset = _syscall(libc, SYS_CREATE_RULESET, attr, ctypes.sizeof(attr), 0)
    if ruleset < 0:
        return _unavailable()
    try:
        for path in readable:
            if not _allow(libc, ruleset, Path(path)):
                return _unavailable()
        if libc.prctl(
            ctypes.c_int(PR_SET_NO_NEW_PRIVS), *(ctypes.c_ulong(v) for v in (1, 0, 0, 0))
        ):
            return _unavailable()
        if _syscall(libc, SYS_RESTRICT_SELF, ruleset, 0) < 0:
            return _unavailable()
    finally:
        os.close(ruleset)
    return version


def _allow(libc: ctypes.CDLL, ruleset: int, path: Path) -> bool:
    """Grant read (and list, for a directory) and execute beneath ``path``. False only when the
    kernel refused a rule; a path that does not exist grants nothing."""

    try:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    except OSError:
        return True
    try:
        rights = READ_DIRECTORY if path.is_dir() else READ_FILE
        rule = _PathBeneathAttr(rights, fd)
        return _syscall(libc, SYS_ADD_RULE, ruleset, RULE_PATH_BENEATH, rule, 0) == 0
    finally:
        os.close(fd)


def _libc() -> ctypes.CDLL | None:
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None
    libc.syscall.restype = ctypes.c_long
    libc.prctl.restype = ctypes.c_int
    return libc


def _syscall(libc: ctypes.CDLL, number: int, *arguments: object) -> int:
    """``syscall(number, *arguments)``, every argument passed as a full 64-bit word: a
    structure by its address, None as NULL, an integer as a ``long``."""

    words = [ctypes.c_long(number)]
    for argument in arguments:
        if argument is None:
            words.append(ctypes.c_void_p(0))
        elif isinstance(argument, ctypes.Structure):
            words.append(ctypes.c_void_p(ctypes.addressof(argument)))
        else:
            words.append(ctypes.c_long(argument))
    return int(libc.syscall(*words))


def _unavailable() -> str:
    code = ctypes.get_errno()
    return f"unavailable: {errno.errorcode.get(code, str(code))}"


__all__ = ["abi", "restrict"]
