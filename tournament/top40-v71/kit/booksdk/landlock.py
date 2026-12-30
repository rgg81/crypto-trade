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
FS_REFER = 1 << 13
FS_TRUNCATE = 1 << 14
FS_IOCTL_DEV = 1 << 15
FS_ALL = (1 << 16) - 1
NET_BIND_TCP = 1 << 0
NET_CONNECT_TCP = 1 << 1
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0
SCOPE_SIGNAL = 1 << 1
READ_DIRECTORY = FS_READ_FILE | FS_READ_DIR | FS_EXECUTE
READ_FILE = FS_READ_FILE | FS_EXECUTE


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
    libc = _libc()
    if libc is None:
        return "unavailable: no libc"
    version = _syscall(libc, SYS_CREATE_RULESET, None, 0, CREATE_RULESET_VERSION)
    return version if version > 0 else _unavailable()


def restrict(readable: Iterable[Path]) -> int | str:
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
