from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from corelib.errors import TimeoutError_

from cppdev.errors import ToolMissingError

# After SIGTERM, how long the process group gets to exit before SIGKILL.
_TERM_GRACE_S = 5


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: int


def _kill_group(proc: subprocess.Popen[str]) -> None:
    """SIGTERM, then SIGKILL, to the whole process group `proc` leads.

    Killing only `proc` would leave its children running: the compilers ninja spawned, the
    tests ctest spawned, the program compute-sanitizer, nsys or ncu launched (and with it a
    GPU context that the next run would share).
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=_TERM_GRACE_S)
            return
        except subprocess.TimeoutExpired:
            continue


def run_command(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout_s: int,
    env: Mapping[str, str] | None = None,
    niceness: int | None = None,
) -> CommandResult:
    """Runs `args` with a hard timeout; never `shell=True` (SEC3), never silently killed.

    `niceness` runs the command under `nice -n <niceness>`: its whole process tree (the
    compilers `cmake --build` spawns, the tests `ctest` spawns) inherits the low priority,
    so a build never starves the host's services.

    The command leads a process group of its own: on timeout the whole group is killed,
    not only the direct child.
    """
    argv = list(args)
    if niceness is not None:
        if shutil.which("nice") is None:
            raise ToolMissingError("nice not found on PATH", details={"tool": "nice"})
        argv = ["nice", "-n", str(niceness), *argv]

    started = monotonic()
    proc = subprocess.Popen(  # noqa: S603 - args is a fixed list, never shell text
        argv,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc)
        # A grandchild that left the group may still hold the pipes: give up on them.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=_TERM_GRACE_S)
        duration_ms = int((monotonic() - started) * 1000)
        raise TimeoutError_(
            f"command timed out after {timeout_s}s and was killed: {args[0]}",
            details={"args": argv, "timeout_s": timeout_s, "duration_ms": duration_ms},
        ) from exc
    except BaseException:
        _kill_group(proc)
        raise
    duration_ms = int((monotonic() - started) * 1000)
    return CommandResult(
        args=tuple(argv),
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration_ms,
    )
