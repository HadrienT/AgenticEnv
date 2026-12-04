from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from corelib.errors import TimeoutError_
from cppdev.runner import run_command


def test_run_command_raises_timeout_error_and_does_not_hang() -> None:
    with pytest.raises(TimeoutError_):
        run_command(["sleep", "5"], cwd=Path.cwd(), timeout_s=1)


def test_run_command_captures_output_and_return_code() -> None:
    result = run_command(["python3", "-c", "print('ok')"], cwd=Path.cwd(), timeout_s=10)

    assert result.returncode == 0
    assert result.stdout.strip() == "ok"


def test_run_command_runs_under_the_requested_niceness() -> None:
    script = "import os; print(os.nice(0))"
    current = int(run_command(["python3", "-c", script], cwd=Path.cwd(), timeout_s=10).stdout)

    result = run_command(["python3", "-c", script], cwd=Path.cwd(), timeout_s=10, niceness=15)

    assert result.args[:3] == ("nice", "-n", "15")
    assert int(result.stdout) == min(current + 15, 19)


def test_run_command_timeout_names_the_command_not_nice() -> None:
    with pytest.raises(TimeoutError_, match="sleep"):
        run_command(["sleep", "5"], cwd=Path.cwd(), timeout_s=1, niceness=15)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0): it is dead for our purpose.
    stat = Path(f"/proc/{pid}/stat")
    return stat.is_file() and stat.read_text().split(") ", 1)[1][0] != "Z"


def test_a_timeout_kills_the_grandchildren_too(tmp_path: Path) -> None:
    """ninja's compilers, ctest's tests, the program under compute-sanitizer: a timeout
    must not leave them running."""
    pid_file = tmp_path / "grandchild.pid"
    script = f"sleep 60 & echo $! > {pid_file}; wait"

    with pytest.raises(TimeoutError_):
        run_command(["sh", "-c", script], cwd=tmp_path, timeout_s=1)

    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(grandchild)


def test_run_command_does_not_wait_on_stdin(tmp_path: Path) -> None:
    result = run_command(["cat"], cwd=tmp_path, timeout_s=5)

    assert result.returncode == 0
    assert result.stdout == ""
