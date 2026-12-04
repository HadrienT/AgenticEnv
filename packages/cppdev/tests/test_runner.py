from __future__ import annotations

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
