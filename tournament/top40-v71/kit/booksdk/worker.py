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
MAX_ERROR_CHARS = 16000
EXIT_BYE, EXIT_BUILD, EXIT_PROTOCOL, EXIT_MEMORY = (0, 1, 2, 3)
USAGE = "usage: python -B -s -m booksdk.worker --strategy <path>"
STRATEGY_FILENAME = "strategy.py"
STRATEGY_MODULE = "strategy"
MEMORY_FAILURE = {"op": "failed", "error": "MemoryError", "memory": True}
_MEMORY_FRAME = json_frame(MEMORY_FAILURE)
_CHAIN_LIMIT = 64
_ModuleType = type(sys)


def load_strategy(path: Path, configuration=None) -> WeeklyStrategy:
    module, _ = strategy_module(path)
    return build_strategy(module, configuration)


def strategy_module(path: Path) -> tuple[_ModuleType, list[str]]:
    source = Path(path).read_bytes()
    code = compile(source, STRATEGY_FILENAME, "exec", dont_inherit=True)
    lines = decode_source(source).splitlines(keepends=True)
    module = _ModuleType(STRATEGY_MODULE)
    module.__file__ = STRATEGY_FILENAME
    show_strategy(module, lines)
    exec(code, module.__dict__)
    return (module, lines)


def show_strategy(module: _ModuleType, lines: list[str]) -> None:
    sys.modules[STRATEGY_MODULE] = module
    size = sum((len(line) for line in lines))
    linecache.cache[STRATEGY_FILENAME] = (size, None, list(lines), STRATEGY_FILENAME)


def build_strategy(module: _ModuleType, configuration=None) -> WeeklyStrategy:
    build = getattr(module, "build_strategy", None)
    if not callable(build):
        raise TypeError(f"{STRATEGY_FILENAME} defines no build_strategy()")
    import inspect

    strategy = build(configuration or {}) if inspect.signature(build).parameters else build()
    if configuration and (not inspect.signature(build).parameters):
        raise TypeError("configured strategies must implement build_strategy(configuration)")
    if not callable(getattr(strategy, "decide", None)):
        raise TypeError(f"build_strategy() returned a {type(strategy).__name__} without decide()")
    return strategy


def traceback_tail(lines: int = TRACEBACK_LINES) -> str:
    text = "\n".join(traceback.format_exc().rstrip("\n").splitlines()[-lines:])
    if len(text) > MAX_ERROR_CHARS:
        text = "..." + text[-(MAX_ERROR_CHARS - 3) :]
    return text


def is_memory_error(error: BaseException) -> bool:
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
        except Exception:
            pass
        pending += [current.__cause__, current.__context__]
    return False


def failure_message(error: BaseException) -> dict:
    try:
        return {"op": "failed", "error": traceback_tail(), "memory": is_memory_error(error)}
    except MemoryError:
        return dict(MEMORY_FAILURE)


def main(argv: Sequence[str] | None = None) -> int:
    sys.dont_write_bytecode = True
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
        print(f"booksdk.worker: {error}", file=sys.stderr)
        return EXIT_PROTOCOL
    _warm_numpy_blas()
    strategy_path = Path(arguments[1])
    confinement = landlock.restrict(readable_roots(strategy_path))
    code = _send(channel, {"op": "up", "landlock": confinement})
    if code is not None:
        return code
    try:
        go = channel.receive()
    except EOFError:
        return EXIT_BYE
    except (ProtocolError, OSError) as error:
        print(f"booksdk.worker: {error}", file=sys.stderr)
        return EXIT_PROTOCOL
    if go == {"op": "bye"}:
        return EXIT_BYE
    if go != {"op": "load"}:
        print(f"booksdk.worker: expected load, got {go!r}", file=sys.stderr)
        return EXIT_PROTOCOL
    try:
        strategy = load_strategy(strategy_path, hello["configuration"])
        _warm_scipy_blas()
    except BaseException as error:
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
            return EXIT_BYE
        except (ProtocolError, OSError, TypeError, ValueError) as error:
            print(f"booksdk.worker: {error}", file=sys.stderr)
            return EXIT_PROTOCOL
        started = time.process_time()
        try:
            if ctx.training is not None and callable(getattr(strategy, "fit", None)):
                strategy.fit(ctx.training)
            reply = encode_result(strategy.decide(ctx))
        except BaseException as error:
            reply = failure_message(error)
        finally:
            ctx.close()
        try:
            reply["cpu"] = float(time.process_time() - started).hex()
        except MemoryError:
            pass
        if channel.broken and (not reply.get("memory")):
            print("booksdk.worker: the broker channel broke during the decision", file=sys.stderr)
            return EXIT_PROTOCOL
        code = _send(channel, reply)
        if code is not None:
            return code
        if reply.get("memory"):
            return EXIT_MEMORY


def readable_roots(strategy: Path) -> list[Path]:
    return [
        Path(sys.base_prefix),
        Path(sys.base_exec_prefix),
        Path(sys.prefix),
        Path(sys.exec_prefix),
        Path(__file__).resolve().parent,
        strategy.resolve().parent,
        Path("/usr"),
        Path("/bin"),
        Path("/lib"),
        Path("/lib64"),
        Path("/etc/ld.so.cache"),
        Path("/etc/localtime"),
        Path("/dev/null"),
        Path("/dev/urandom"),
        Path("/proc/self"),
        Path("/sys/devices/system/cpu"),
    ]


def _warm_numpy_blas() -> None:
    small = np.ones((16, 16))
    small @ small


def _warm_scipy_blas() -> None:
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
    protocol_in, protocol_out = (os.dup(0), os.dup(1))
    os.dup2(2, 1)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    sys.stdout = sys.stderr
    sys.stdin = open(os.devnull, encoding="utf-8")
    return (os.fdopen(protocol_in, "rb"), os.fdopen(protocol_out, "wb"))


def _send(channel: Channel, message: dict) -> int | None:
    try:
        channel.send(message)
    except MemoryError:
        try:
            channel.send_frame(_MEMORY_FRAME)
        except BaseException:
            pass
        return EXIT_MEMORY
    except (OSError, ValueError, ProtocolError) as error:
        print(f"booksdk.worker: {error}", file=sys.stderr)
        return EXIT_PROTOCOL
    return None


if __name__ == "__main__":
    sys.exit(main())
