"""The strategy worker: ``python -B -s -m t9sdk.worker --strategy <path>``.

Run from the parent directory of the ``t9sdk`` package, with the broker on the other end of its
stdin and stdout. It holds no data: the only way to the market is its ``RemoteContext``.

1. It keeps private copies of the real stdin and stdout for the protocol, points file descriptor
   1 and ``sys.stdout`` at stderr, and file descriptor 0 and ``sys.stdin`` at ``/dev/null``, so
   nothing a strategy prints or reads can touch a frame.
2. It reads ``hello``, warms numpy's BLAS (below), confines itself with Landlock and answers
   ``{"op": "up", "landlock": <ABI> | "unavailable: <errno name>"}``: the launcher, the
   interpreter, the SDK and the protocol all work, and no strategy code has run yet. Anything that
   goes wrong before ``up`` is the organizer's (the broker raises ``LauncherError``); everything
   after it is the strategy's. It then waits for the broker's ``{"op": "load"}``: the broker
   hands the ``up`` report to its ``on_up`` first, and a worker it refuses (say, unconfined) is
   killed before any strategy byte runs.
3. It runs the strategy file -- its bytes, compiled here; never a compiled file the import
   machinery might find instead (R-STRATEGY-FROM-SOURCE) -- and calls its ``build_strategy()``
   once, warms scipy's BLAS if the strategy imported it, then answers ``ready`` (or ``failed``
   with the traceback, and exits). The strategy is never imported, so no bytecode stands in for
   it; the submission directory holds ``strategy.py`` alone (the broker refuses anything else).
   Its module is ``strategy`` with ``__file__ == "strategy.py"`` wherever it runs
   (R-STRATEGY-IDENTITY). Libraries load as usual, cached bytecode included, from the
   environment the worker was started in -- under bwrap the organizer's, mounted read-only; in
   plain mode whichever the caller chose -- and the worker writes no bytecode
   (``sys.dont_write_bytecode``).
4. For each ``decide`` it calls ``decide(ctx)`` and answers ``book`` (or ``failed`` with the last
   20 lines of the traceback; any exception counts, ``SystemExit`` included), then closes the
   context. The answer carries ``"cpu"``: its own ``time.process_time()`` over the decision, as
   ``float.hex()``, which the broker uses only where it cannot read ``/proc``. On ``bye`` it
   exits.

Memory (R-WORKER-MEMORY). The broker starts the worker under an address-space cap
(``RLIMIT_AS``). Running out shows as a ``MemoryError`` -- or as ``std::bad_alloc`` from C++
libraries such as LightGBM -- somewhere in the exception's chain. Such a failure is reported with
``"memory": true``, from a message prepared at start when nothing else can be allocated, and the
worker then exits with ``EXIT_MEMORY``: the broker starts a fresh one for the next Monday. The
bundled OpenBLAS spins forever when it cannot map its work buffer, so the worker makes one small
matrix product in numpy's BLAS before ``up`` and in scipy's (when the strategy imported it) before
``ready``: the buffer is mapped while there is room, and later products raise ``MemoryError``
instead of spinning.

Landlock (R-WORKER-LANDLOCK, ``t9sdk.landlock``). Before the strategy is imported -- with only
the SDK and its own modules loaded -- the worker gives up every filesystem right but reading and
executing beneath the places code lives (``readable_roots``), and every TCP bind and connect. A
strategy can then open no file outside those paths and write no file's content anywhere,
whatever route to the file API it finds. A strategy may not reach a file, the network or another
process by any route; known limitations of this confinement are recorded by the organizer. Where
Landlock is unavailable, ``up`` says why and the worker runs on unrestricted.

Exit codes: 0 after ``bye`` or when the broker goes away, 1 when the strategy could not be built,
2 on a protocol violation, 3 after a memory failure.
"""

# Forked from /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top50-v4/src/crypto_trade/cup50v5/strategy_worker.py @ untracked:sha256:67622567c89e (length-prefixed J/A frames instead of JSON lines; file-descriptor-level redirection instead of redirect_stdout; strategy compiled from its source bytes; hello/up/ready handshake; tracebacks instead of a 500-character message; book floats as float.hex(); memory failures)  # noqa: E501
#
# Organizer note: this module ships in the team kit as ``t9sdk.worker``; it may import only the
# standard library, numpy, pandas and pyarrow, and other SDK modules relatively.

from __future__ import annotations

import linecache
import os
import sys
import time
import traceback
from collections.abc import Sequence
from importlib.util import decode_source
from pathlib import Path

import numpy as np

from . import landlock
from .api import WeeklyStrategy
from .remote import Channel, remote_context
from .rpc import ProtocolError, decode_limits, encode_result, json_frame

TRACEBACK_LINES = 20
MAX_ERROR_CHARS = 16_000
EXIT_BYE, EXIT_BUILD, EXIT_PROTOCOL, EXIT_MEMORY = 0, 1, 2, 3
USAGE = "usage: python -B -s -m t9sdk.worker --strategy <path>"
STRATEGY_FILENAME = "strategy.py"
"""A strategy's ``__file__`` and the file name its code is compiled under, in every mode -- plain,
bwrap or in-process -- so its identity never depends on where the file sits
(R-STRATEGY-IDENTITY). Its source is registered in ``linecache`` under this name, so tracebacks
show its lines and ``inspect.getsource`` reads them."""
STRATEGY_MODULE = "strategy"
"""A strategy module's ``__name__``, in every mode (R-STRATEGY-IDENTITY)."""
MEMORY_FAILURE = {"op": "failed", "error": "MemoryError", "memory": True}
"""The memory failure sent when even formatting a traceback would need memory."""

_MEMORY_FRAME = json_frame(MEMORY_FAILURE)  # built now, while memory is free
_CHAIN_LIMIT = 64
_ModuleType = type(sys)  # types.ModuleType, without importing types (the SDK allowlist)


def load_strategy(path: Path, configuration=None) -> WeeklyStrategy:
    """Run a strategy file as a fresh module ``strategy`` and return its ``build_strategy()``.

    A file without ``build_strategy``, or a result without a callable ``decide``, is a
    ``TypeError``. See ``strategy_module``."""

    module, _ = strategy_module(path)
    return build_strategy(module, configuration)


def strategy_module(path: Path) -> tuple[_ModuleType, list[str]]:
    """Run a strategy file's bytes as a fresh module and return it with its source lines.

    Exactly the file's bytes run (R-STRATEGY-FROM-SOURCE): they are read and compiled here and
    executed in a new module object -- never through the import machinery, which could run a
    compiled ``__pycache__`` file in their place, even one that does not match them. The
    compilation inherits no ``__future__`` flag from this module. The identity is the same in
    every mode (R-STRATEGY-IDENTITY): ``__name__`` is ``STRATEGY_MODULE``, ``__file__`` and the
    code's file name are ``STRATEGY_FILENAME``, and ``show_strategy`` registers the module in
    ``sys.modules`` and its source in ``linecache`` before the code runs. The source lines are
    decoded as the interpreter decodes a source file (coding cookie, BOM, newlines).
    """

    source = Path(path).read_bytes()
    code = compile(source, STRATEGY_FILENAME, "exec", dont_inherit=True)
    lines = decode_source(source).splitlines(keepends=True)
    module = _ModuleType(STRATEGY_MODULE)
    module.__file__ = STRATEGY_FILENAME
    show_strategy(module, lines)
    exec(code, module.__dict__)
    return module, lines


def show_strategy(module: _ModuleType, lines: list[str]) -> None:
    """Make ``module`` this process's ``strategy``: ``sys.modules["strategy"]``, and the source
    lines ``linecache`` serves for ``strategy.py`` (an entry without a modification time, which
    ``linecache.checkcache`` never drops)."""

    sys.modules[STRATEGY_MODULE] = module
    size = sum(len(line) for line in lines)
    linecache.cache[STRATEGY_FILENAME] = (size, None, list(lines), STRATEGY_FILENAME)


def build_strategy(module: _ModuleType, configuration=None) -> WeeklyStrategy:
    """``module.build_strategy()``, checked: a missing ``build_strategy``, or a result without a
    callable ``decide``, is a ``TypeError``."""

    build = getattr(module, "build_strategy", None)
    if not callable(build):
        raise TypeError(f"{STRATEGY_FILENAME} defines no build_strategy()")
    import inspect

    strategy = build(configuration or {}) if inspect.signature(build).parameters else build()
    if configuration and not inspect.signature(build).parameters:
        raise TypeError("configured strategies must implement build_strategy(configuration)")
    if not callable(getattr(strategy, "decide", None)):
        raise TypeError(f"build_strategy() returned a {type(strategy).__name__} without decide()")
    return strategy


def traceback_tail(lines: int = TRACEBACK_LINES) -> str:
    """The last ``lines`` lines of the exception being handled, at most ``MAX_ERROR_CHARS``."""

    text = "\n".join(traceback.format_exc().rstrip("\n").splitlines()[-lines:])
    if len(text) > MAX_ERROR_CHARS:
        text = "..." + text[-(MAX_ERROR_CHARS - 3) :]
    return text


def is_memory_error(error: BaseException) -> bool:
    """Whether running out of memory is anywhere in ``error``'s chain (its causes and contexts):
    a ``MemoryError`` (numpy's and pyarrow's are subclasses), or a C++ ``std::bad_alloc`` that a
    library re-raised as its own error (LightGBM does). A message that cannot even be formatted
    does not count."""

    seen: set[int] = set()
    pending = [error]
    while pending and len(seen) < _CHAIN_LIMIT:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, MemoryError):
            return True
        try:
            if "bad_alloc" in str(current):
                return True
        except MemoryError:
            return True
        except Exception:  # an exception whose __str__ fails says nothing about memory
            pass
        pending += [current.__cause__, current.__context__]
    return False


def failure_message(error: BaseException) -> dict:
    """The ``failed`` message for ``error``, the exception being handled."""

    try:
        return {"op": "failed", "error": traceback_tail(), "memory": is_memory_error(error)}
    except MemoryError:
        return dict(MEMORY_FAILURE)


def main(argv: Sequence[str] | None = None) -> int:
    sys.dont_write_bytecode = True  # before anything strategy-related runs
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 2 or arguments[0] != "--strategy":
        print(USAGE, file=sys.stderr)
        return EXIT_PROTOCOL
    channel = Channel(*_protocol_streams())
    try:
        hello = channel.receive()
        if hello.get("op") != "hello" or set(hello) != {"op", "limits", "seed", "configuration"}:
            raise ProtocolError(f"expected hello, got {hello!r}")
        limits = decode_limits(hello["limits"])
        seed = hello["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise ProtocolError(f"the run seed must be a non-negative int, got {seed!r}")
    except (ProtocolError, EOFError, OSError) as error:
        print(f"t9sdk.worker: {error}", file=sys.stderr)
        return EXIT_PROTOCOL
    _warm_numpy_blas()  # a failure here propagates: the broker reads it as a launcher fault
    strategy_path = Path(arguments[1])
    confinement = landlock.restrict(readable_roots(strategy_path))
    code = _send(channel, {"op": "up", "landlock": confinement})
    if code is not None:
        return code
    try:  # no strategy byte runs before the broker has seen "up" and says "load"
        go = channel.receive()
    except EOFError:
        return EXIT_BYE  # the broker went away (or refused this worker and killed it)
    except (ProtocolError, OSError) as error:
        print(f"t9sdk.worker: {error}", file=sys.stderr)
        return EXIT_PROTOCOL
    if go == {"op": "bye"}:
        return EXIT_BYE
    if go != {"op": "load"}:
        print(f"t9sdk.worker: expected load, got {go!r}", file=sys.stderr)
        return EXIT_PROTOCOL

    try:
        strategy = load_strategy(strategy_path, hello["configuration"])
        _warm_scipy_blas()
    except BaseException as error:  # whatever the import or the build raised is reported
        failure = failure_message(error)
        code = _send(channel, failure)
        return code if code is not None else EXIT_MEMORY if failure["memory"] else EXIT_BUILD
    code = _send(channel, {"op": "ready"})
    if code is not None:
        return code

    while True:
        try:
            message = channel.receive()
            if message.get("op") == "bye":
                return EXIT_BYE
            ctx = remote_context(channel, message, limits=limits, seed=seed)
        except EOFError:
            return EXIT_BYE  # the broker went away
        except (ProtocolError, OSError, TypeError, ValueError) as error:
            print(f"t9sdk.worker: {error}", file=sys.stderr)
            return EXIT_PROTOCOL
        started = time.process_time()
        try:
            if ctx.training is not None and callable(getattr(strategy, "fit", None)):
                strategy.fit(ctx.training)
            reply = encode_result(strategy.decide(ctx))
        except BaseException as error:  # SystemExit and KeyboardInterrupt are the strategy's
            reply = failure_message(error)
        finally:
            ctx.close()
        try:  # the decision's CPU, for a broker that cannot read /proc (R-KIT-PROC-FALLBACK)
            reply["cpu"] = float(time.process_time() - started).hex()
        except MemoryError:
            pass
        if channel.broken and not reply.get("memory"):
            print("t9sdk.worker: the broker channel broke during the decision", file=sys.stderr)
            return EXIT_PROTOCOL
        code = _send(channel, reply)
        if code is not None:
            return code
        if reply.get("memory"):
            return EXIT_MEMORY  # the broker starts a fresh worker for the next Monday


def readable_roots(strategy: Path) -> list[Path]:
    """What a confined worker may still read (and execute) beneath: where the code it can import
    lives, and the few system files libraries read when they load. Nothing else -- no data, no
    home directory, no other team's files -- and nothing is writable. A path that does not exist
    (``/etc`` and ``/sys`` are not in the bwrap sandbox) grants nothing."""

    return [
        Path(sys.base_prefix),  # the interpreter: the standard library and its extensions
        Path(sys.base_exec_prefix),
        Path(sys.prefix),  # the venv: numpy, pandas, pyarrow and the libraries a strategy may use
        Path(sys.exec_prefix),
        Path(__file__).resolve().parent,  # the t9sdk package (its lazy imports), nothing beside it
        strategy.resolve().parent,  # the strategy's own directory
        Path("/usr"),  # the system libraries and data the runtime loads (libstdc++, libgomp, ...)
        Path("/bin"),  # its own bind mount under bwrap, so not beneath /usr there (/bin/sh)
        Path("/lib"),
        Path("/lib64"),
        Path("/etc/ld.so.cache"),  # the dynamic loader's index, read whenever dlopen() runs
        Path("/etc/localtime"),  # the local zone, read by glibc and zoneinfo
        Path("/dev/null"),
        Path("/dev/urandom"),
        Path("/proc/self"),  # the process's own status, descriptors and maps (numpy, OpenBLAS)
        Path("/sys/devices/system/cpu"),  # CPU counts: os.cpu_count(), OpenBLAS and OpenMP
    ]


def _warm_numpy_blas() -> None:
    """One small matrix product in numpy's BLAS, so its OpenBLAS maps its work buffer now (see
    the module docstring)."""

    small = np.ones((16, 16))
    small @ small


def _warm_scipy_blas() -> None:
    """The same in scipy's BLAS, when the strategy imported it. Only running out of memory is an
    error here; anything else odd about the library is left for ``decide`` to meet."""

    blas = sys.modules.get("scipy.linalg.blas")
    if blas is None:
        return
    small = np.ones((16, 16))
    try:
        blas.dgemm(1.0, small, small)
    except MemoryError:
        raise
    except Exception:
        pass


def _protocol_streams() -> tuple[object, object]:
    """Private copies of the real stdin and stdout for the protocol; fd 0 and 1, and
    ``sys.stdin`` and ``sys.stdout``, then point at ``/dev/null`` and stderr."""

    protocol_in, protocol_out = os.dup(0), os.dup(1)  # non-inheritable by default
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    sys.stdout = sys.stderr
    sys.stdin = open(os.devnull, encoding="utf-8")  # lives as long as the process
    return os.fdopen(protocol_in, "rb"), os.fdopen(protocol_out, "wb")


def _send(channel: Channel, message: dict) -> int | None:
    """Send ``message``: None when it went out, else the code the worker must exit with --
    ``EXIT_MEMORY`` when there was no memory left to send it (the prepared memory failure goes
    instead, if it can), ``EXIT_PROTOCOL`` when the wire failed."""

    try:
        channel.send(message)
    except MemoryError:
        try:
            channel.send_frame(_MEMORY_FRAME)
        except BaseException:  # nothing left to report with; the exit code says "memory"
            pass
        return EXIT_MEMORY
    except (OSError, ValueError, ProtocolError) as error:
        print(f"t9sdk.worker: {error}", file=sys.stderr)
        return EXIT_PROTOCOL
    return None


if __name__ == "__main__":
    sys.exit(main())
