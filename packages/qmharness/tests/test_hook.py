"""The Stop hook decides from a fake target repo: a real interpreter (this one, linked
in as the repo's venv), an empty module file, and a transcript in Claude Code's format."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Any

import pytest
from qmharness.config import load_qmharness_config
from qmharness.hook import HookOutcome, edited_sources, run_stop_hook
from qmharness.schemas import BuildFingerprint, CaseResult, RunReport, Verdict


@pytest.fixture(autouse=True)
def _cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "quant-modeling"
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").symlink_to(sys.executable)
    for name in ("include", "src", "bindings", "tests", "api/app"):
        (root / name).mkdir(parents=True)
    (root / "src" / "engine.cpp").write_text("")
    (root / "api" / "app" / "pricing_service.py").write_text("")
    (root / "tests" / "test_engine.cpp").write_text("")
    module = root / "build" / f"quantmodeling{EXTENSION_SUFFIXES[0]}"
    module.parent.mkdir()
    module.write_bytes(b"module v1")
    _set_mtimes(root, sources=1_000.0, module=2_000.0)
    return root


@pytest.fixture
def golden_dir(tmp_path: Path) -> Path:
    path = tmp_path / "golden"
    path.mkdir()
    (path / "cases.yaml").write_text("[]\n")
    return path


def _set_mtimes(root: Path, *, sources: float, module: float) -> None:
    os.utime(root / "src" / "engine.cpp", (sources, sources))
    os.utime(root / "build" / f"quantmodeling{EXTENSION_SUFFIXES[0]}", (module, module))


def _transcript(tmp_path: Path, *edited: Path) -> Path:
    path = tmp_path / "session.jsonl"
    lines = [json.dumps({"type": "user", "message": {"content": "fix the engine"}})]
    for file_path in edited:
        block = {"type": "tool_use", "name": "Edit", "input": {"file_path": str(file_path)}}
        lines.append(json.dumps({"type": "assistant", "message": {"content": [block]}}))
    path.write_text("\n".join(lines) + "\n")
    return path


def _report(*verdicts: Verdict) -> RunReport:
    now = datetime.now(UTC)
    results = [
        CaseResult(case_id=f"case_{i}", family="golden", verdict=v, message=f"msg {i}")
        for i, v in enumerate(verdicts)
    ]
    return RunReport(
        run_id="r",
        mode="quick",
        started_at=now,
        ended_at=now,
        fingerprint=BuildFingerprint(
            commit="c",
            build_preset="p",
            compiler="c",
            compiler_version="v",
            optimization="o",
            module_path="m",
            module_sha256="0" * 64,
        ),
        results=results,
        summary={v: sum(1 for r in results if r.verdict == v) for v in ("pass", "fail", "warn")},
    )


class _Runs:
    def __init__(self, report: RunReport) -> None:
        self.report = report
        self.calls = 0

    def __call__(self, root: Path) -> RunReport:
        self.calls += 1
        return self.report


def _hook(
    repo: Path,
    golden_dir: Path,
    transcript: Path,
    run_quick: Callable[[Path], RunReport],
    **payload: Any,
) -> HookOutcome:
    return run_stop_hook(
        {"cwd": str(repo / "src"), "transcript_path": str(transcript), **payload},
        config=load_qmharness_config(),
        golden_dir=golden_dir,
        run_quick=run_quick,
        harness_command="qm run --root .",
    )


def test_nothing_happens_outside_the_target_repo(tmp_path: Path, golden_dir: Path) -> None:
    runs = _Runs(_report("fail"))
    outcome = _hook(tmp_path, golden_dir, _transcript(tmp_path, tmp_path / "x.cpp"), runs)

    assert outcome == HookOutcome()
    assert runs.calls == 0


def test_a_session_that_did_not_edit_the_sources_is_left_alone(
    repo: Path, golden_dir: Path, tmp_path: Path
) -> None:
    runs = _Runs(_report("fail"))
    transcript = _transcript(tmp_path, repo / "tests" / "test_engine.cpp")

    assert _hook(repo, golden_dir, transcript, runs) == HookOutcome()
    assert runs.calls == 0


def test_a_stale_module_blocks_once_and_asks_for_a_rebuild(
    repo: Path, golden_dir: Path, tmp_path: Path
) -> None:
    _set_mtimes(repo, sources=3_000.0, module=2_000.0)
    runs = _Runs(_report("pass"))
    transcript = _transcript(tmp_path, repo / "src" / "engine.cpp")

    first = _hook(repo, golden_dir, transcript, runs)
    second = _hook(repo, golden_dir, transcript, runs)

    assert first.block_reason is not None
    assert "import quantmodeling" in first.block_reason
    assert "src/engine.cpp" in first.block_reason
    assert second.block_reason is None
    assert second.message is not None and "older than the C++ sources" in second.message
    assert runs.calls == 0


def test_a_failure_on_a_fresh_module_blocks_with_the_failing_cases(
    repo: Path, golden_dir: Path, tmp_path: Path
) -> None:
    runs = _Runs(_report("pass", "fail", "warn"))
    transcript = _transcript(tmp_path, repo / "src" / "engine.cpp")

    outcome = _hook(repo, golden_dir, transcript, runs)

    assert outcome.block_reason is not None
    assert "1 pass, 1 fail, 1 warn" in outcome.block_reason
    assert "- case_1: msg 1" in outcome.block_reason
    assert "case_2" not in outcome.block_reason
    assert json.loads(outcome.to_json())["decision"] == "block"


def test_it_never_blocks_twice_in_a_row(repo: Path, golden_dir: Path, tmp_path: Path) -> None:
    runs = _Runs(_report("fail"))
    transcript = _transcript(tmp_path, repo / "src" / "engine.cpp")

    outcome = _hook(repo, golden_dir, transcript, runs, stop_hook_active=True)

    assert outcome.block_reason is None
    assert outcome.message is not None and "still failing" in outcome.message


def test_the_verdict_is_cached_per_module_and_case_set(
    repo: Path, golden_dir: Path, tmp_path: Path
) -> None:
    runs = _Runs(_report("pass"))
    transcript = _transcript(tmp_path, repo / "src" / "engine.cpp")

    first = _hook(repo, golden_dir, transcript, runs)
    _hook(repo, golden_dir, transcript, runs)
    (golden_dir / "cases.yaml").write_text("[] # changed\n")
    _hook(repo, golden_dir, transcript, runs)
    (repo / "build" / f"quantmodeling{EXTENSION_SUFFIXES[0]}").write_bytes(b"module v2")
    _hook(repo, golden_dir, transcript, runs)

    assert first == HookOutcome(message="qmharness quick: 1 pass, 0 fail, 0 warn")
    assert runs.calls == 3


def test_edited_sources_reads_edit_and_write_inside_the_source_dirs(
    repo: Path, tmp_path: Path
) -> None:
    transcript = _transcript(
        tmp_path, repo / "src" / "engine.cpp", repo / "tests" / "test_engine.cpp"
    )
    with transcript.open("a") as handle:
        handle.write("not json\n")
        write = {"type": "tool_use", "name": "Write", "input": {"file_path": "include/x.hpp"}}
        handle.write(json.dumps({"type": "assistant", "message": {"content": [write]}}) + "\n")

    found = edited_sources(transcript, repo, ["include", "src", "bindings"])

    assert found == [str((repo / "src" / "engine.cpp").resolve())]


def test_an_edit_of_the_pricing_python_reruns_the_harness(
    repo: Path, golden_dir: Path, tmp_path: Path
) -> None:
    runs = _Runs(_report("pass"))
    service = repo / "api" / "app" / "pricing_service.py"
    transcript = _transcript(tmp_path, service)

    _hook(repo, golden_dir, transcript, runs)
    service.write_text("STEPS = 64\n")
    os.utime(service, (5_000.0, 5_000.0))
    second = _hook(repo, golden_dir, transcript, runs)

    assert runs.calls == 2  # same module, but the pricing Python moved
    assert second.message == "qmharness quick: 1 pass, 0 fail, 0 warn"


def test_a_timeout_is_not_called_a_wrong_price(
    repo: Path, golden_dir: Path, tmp_path: Path
) -> None:
    """Issue #114: a case killed at its time budget returned no price at all."""
    transcript = _transcript(tmp_path, repo / "src" / "engine.cpp")
    only_slow = _report("pass", "fail")
    only_slow.summary["timeout"] = 1
    both = _report("fail", "fail")
    both.summary["timeout"] = 1

    slow = _hook(repo, golden_dir, transcript, _Runs(only_slow)).block_reason
    (golden_dir / "cases.yaml").write_text("[] # another case set\n")
    mixed = _hook(repo, golden_dir, transcript, _Runs(both)).block_reason

    assert slow is not None and "1 fail (1 timed out: no price)" in slow
    assert "no longer match" not in slow and "not a wrong price" in slow
    assert mixed is not None and "no longer match" in mixed and "not a wrong price" in mixed
