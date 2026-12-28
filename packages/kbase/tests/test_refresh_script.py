"""Issue #71: the monthly refresh's comment says which step failed, and why."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from corelib.config import repo_root

# Stands for `uv` and `gh`: a kbase command listed in FAKE_FAILURES fails with its message.
_FAKE = """#!{python}
import json, os, subprocess, sys
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
if name == "gh":
    open(os.environ["COMMENT"], "w").write(args[-1])
    sys.exit(0)
if args[1] == "python":
    sys.exit(subprocess.run([sys.executable, *args[2:]]).returncode)
command = args[2]
if command == "ingest":
    print(json.dumps({{"documents_ingested": 1}}, indent=2))
elif command == "check-sources":
    print("0 incomplete of 3 checked")
else:
    print("{{}}")
sys.stdout.flush()
code, message = json.loads(os.environ["FAKE_FAILURES"]).get(command, (0, ""))
print(message, file=sys.stderr)
sys.exit(code)
"""


def _refresh(tmp_path: Path, failures: str) -> tuple[int, str]:
    repo, home = tmp_path / "repo", tmp_path / "home"
    script = repo / "infra/scripts/kbase-regulation-refresh.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(repo_root() / "infra/scripts" / script.name, script)
    (repo / ".env").write_text(f"AGX_PATHS_DOCUMENTS_DIR={tmp_path}/docs\n")
    (repo / "documents").mkdir()
    (repo / "documents/manifest-regulation.yaml").write_text("documents: []\n")
    (repo / "configs/harvest").mkdir(parents=True)
    (repo / "configs/harvest/regulation-wave1.yaml").write_text("documents: []\n")
    (home / ".local/bin").mkdir(parents=True)
    for name in ("uv", "gh"):
        fake = home / ".local/bin" / name
        fake.write_text(_FAKE.format(python=sys.executable))
        fake.chmod(0o755)
    comment = tmp_path / "comment"
    env = {**os.environ, "HOME": str(home), "COMMENT": str(comment), "FAKE_FAILURES": failures}
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=120
    )
    assert result.stdout.strip() == comment.read_text().strip()  # what Airflow's log shows
    return result.returncode, comment.read_text()


def test_refresh_without_failure_lists_no_step(tmp_path: Path) -> None:
    code, comment = _refresh(tmp_path, "{}")
    assert code == 0
    assert "status OK" in comment and "failed" not in comment
    assert "manifest-regulation 1" in comment


@pytest.mark.parametrize(
    ("command", "code", "reason"),
    [
        ("harvest-basel", 1, "harvest-basel failed: CRE20: HTTP 404"),
        ("harvest-regulation", 1, "harvest-regulation failed: us-x: HTTP 503"),
        ("verify", 1, "verify failed: equations_orphaned: 3"),
        # One document of the manifest fails, the others pass: exit code 0.
        ("ingest", 0, "ingest failed: parsing exceeded 120s"),
    ],
)
def test_refresh_names_the_failed_step_and_its_reason(
    tmp_path: Path, command: str, code: int, reason: str
) -> None:
    status, comment = _refresh(tmp_path, f'{{"{command}": [{code}, "{reason}"]}}')
    assert status == 1 and "status FAILED" in comment
    (line,) = [line for line in comment.splitlines() if reason in line]
    assert line.startswith(f"  - `kbase {command}")
    assert comment.count("  - `") == 1  # the other steps ran and are not blamed
