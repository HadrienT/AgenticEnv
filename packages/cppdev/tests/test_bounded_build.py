"""Builds are bounded (issue #97): `--parallel` capped, `nice` applied, the build tree taken
from the configured layout when no preset is given."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

import cppdev.build as build_mod
import pytest
from cppdev.build import bounded_jobs, build, configure
from cppdev.errors import ProjectDiscoveryError
from cppdev.runner import CommandResult
from cppdev.schemas import BuildRequest, ConfigureRequest

_PRESETS = (
    '{"version": 3, "configurePresets": ['
    '{"name": "default", "binaryDir": "${sourceDir}/build"},'
    '{"name": "debug", "inherits": "default"},'
    '{"name": "cuda", "inherits": "default", "binaryDir": "${sourceDir}/build-cuda"}]}'
)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        timeout_s: int,
        env: Mapping[str, str] | None = None,
        niceness: int | None = None,
    ) -> CommandResult:
        self.calls.append({"args": list(args), "env": env, "niceness": niceness})
        return CommandResult(tuple(args), 0, "", "", 1)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "CMakePresets.json").write_text(_PRESETS, encoding="utf-8")
    for tree in ("build", "build-cuda"):
        (tmp_path / tree).mkdir()
        (tmp_path / tree / "CMakeCache.txt").write_text("", encoding="utf-8")
    return tmp_path


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    rec = _Recorder()
    monkeypatch.setattr(build_mod, "run_command", rec)
    monkeypatch.setattr(build_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    return rec


def _parallel(call: dict[str, object]) -> str | None:
    args = call["args"]
    assert isinstance(args, list)
    return args[args.index("--parallel") + 1] if "--parallel" in args else None


@pytest.mark.parametrize(
    ("requested", "default", "maximum", "expected"),
    [
        (None, 24, 24, 24),
        (64, 24, 24, 24),
        (8, 24, 24, 8),
        (None, 16, 24, 16),
        (None, None, 24, 24),
        (None, None, None, None),
        (64, None, None, 64),
    ],
)
def test_bounded_jobs(
    requested: int | None, default: int | None, maximum: int | None, expected: int | None
) -> None:
    assert bounded_jobs(requested, default=default, maximum=maximum) == expected


def test_build_without_jobs_runs_at_the_cap_under_nice(project: Path, recorder: _Recorder) -> None:
    report = build(BuildRequest(preset="cuda"), root=project, max_jobs=24, niceness=15)

    (call,) = recorder.calls
    assert _parallel(call) == "24"
    assert call["niceness"] == 15
    assert (report.jobs, report.nice) == (24, 15)


def test_build_caps_a_caller_asking_for_more_jobs(project: Path, recorder: _Recorder) -> None:
    build(BuildRequest(preset="cuda", jobs=96), root=project, max_jobs=24, niceness=15)

    assert _parallel(recorder.calls[0]) == "24"


def test_build_keeps_a_caller_asking_for_fewer_jobs(project: Path, recorder: _Recorder) -> None:
    build(BuildRequest(preset="cuda", jobs=4), root=project, max_jobs=24, niceness=15)

    assert _parallel(recorder.calls[0]) == "4"


def test_clean_rebuild_is_niced_too(project: Path, recorder: _Recorder) -> None:
    build(BuildRequest(preset="cuda", clean=True), root=project, max_jobs=24, niceness=15)

    assert [c["niceness"] for c in recorder.calls] == [15, 15]


def test_build_without_a_preset_uses_the_preferred_tree(project: Path, recorder: _Recorder) -> None:
    report = build(
        BuildRequest(target="quantModeling_tests"),
        root=project,
        max_jobs=24,
        preferred_build_dirs=["build-cuda"],
    )

    args = recorder.calls[0]["args"]
    assert isinstance(args, list)
    assert args[:3] == ["cmake", "--build", str(project / "build-cuda")]
    assert report.build_dir == str(project / "build-cuda")
    assert report.preset == "cuda"


def test_an_explicit_preset_wins_over_the_preferred_tree(
    project: Path, recorder: _Recorder
) -> None:
    report = build(BuildRequest(preset="debug"), root=project, preferred_build_dirs=["build-cuda"])

    assert report.build_dir == str(project / "build")


def test_build_of_an_unconfigured_tree_says_to_configure(
    project: Path, recorder: _Recorder
) -> None:
    (project / "build-cuda" / "CMakeCache.txt").unlink()

    with pytest.raises(ProjectDiscoveryError, match="cpp.configure with preset 'cuda'"):
        build(BuildRequest(), root=project, preferred_build_dirs=["build-cuda"])
    assert recorder.calls == []


def test_configure_is_niced_and_bounds_vcpkg_port_builds(
    project: Path, recorder: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VCPKG_MAX_CONCURRENCY", raising=False)

    report = configure(ConfigureRequest(preset="cuda"), root=project, max_jobs=24, niceness=15)

    (call,) = recorder.calls
    env = call["env"]
    assert isinstance(env, Mapping)
    assert env["VCPKG_MAX_CONCURRENCY"] == "24"
    assert call["niceness"] == 15
    assert report.nice == 15


def test_configure_keeps_a_vcpkg_concurrency_set_by_the_environment(
    project: Path, recorder: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VCPKG_MAX_CONCURRENCY", "4")

    configure(ConfigureRequest(preset="cuda"), root=project, max_jobs=24)

    assert recorder.calls[0]["env"] is None


def test_a_real_bounded_build_compiles_and_reports_its_settings(cmake_project: Path) -> None:
    configure(ConfigureRequest(preset="dev"), root=cmake_project, niceness=15)

    report = build(
        BuildRequest(preset="dev", target="hello", jobs=64),
        root=cmake_project,
        max_jobs=2,
        niceness=15,
    )

    assert report.ok is True
    assert (report.jobs, report.nice) == (2, 15)
