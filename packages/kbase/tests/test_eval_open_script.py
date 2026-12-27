"""Issue #85: the measurement script runs on the copy of the base only."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from corelib.config import repo_root


@pytest.mark.parametrize("name", [None, "", "agenticenv", "agenticenv_eval2"])
def test_the_evaluation_script_refuses_any_other_database(name: str | None, tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "AGX_DB_NAME"}
    if name is not None:
        env["AGX_DB_NAME"] = name
    script = repo_root() / "infra" / "scripts" / "kbase-eval-open.sh"
    out = tmp_path / "out"
    done = subprocess.run(
        ["bash", str(script), str(out)], env=env, capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 2 and "refusing to run" in done.stderr
    assert not out.exists()
