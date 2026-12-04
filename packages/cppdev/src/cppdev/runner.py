from __future__ import annotations

import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from corelib.errors import TimeoutError_

from cppdev.errors import ToolMissingError


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: int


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
    """
    from time import monotonic

    argv = list(args)
    if niceness is not None:
        if shutil.which("nice") is None:
            raise ToolMissingError("nice not found on PATH", details={"tool": "nice"})
        argv = ["nice", "-n", str(niceness), *argv]

    started = monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - args is a fixed list, never shell text
            argv,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        duration_ms = int((monotonic() - started) * 1000)
        raise TimeoutError_(
            f"command timed out after {timeout_s}s: {args[0]}",
            details={"args": argv, "timeout_s": timeout_s, "duration_ms": duration_ms},
        ) from exc
    duration_ms = int((monotonic() - started) * 1000)
    return CommandResult(
        args=tuple(argv),
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        duration_ms=duration_ms,
    )
