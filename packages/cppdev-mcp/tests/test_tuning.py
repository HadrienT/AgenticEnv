"""The `cpp.*` tools apply `configs/cppdev.yaml` (issue #97): what reaches the cppdev
functions is the configured cap, nice and build layout, not the library's unbounded defaults."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from cppdev.config import CppdevConfig
from cppdev.schemas import (
    BuildReport,
    DiagnosticsReport,
    DiagnosticsSummary,
    TestCaseResult,
    TestReport,
)
from cppdev_mcp.schemas import McpServerConfig
from cppdev_mcp.server import build_server
from cppdev_mcp.tools import build as build_tool
from cppdev_mcp.tools import dispatch as dispatch_mod
from cppdev_mcp.tools import test as test_tool

_TUNING = CppdevConfig.model_validate(
    {
        "build": {"parallelism_max": 24, "nice": 15, "preferred_build_dirs": ["build-cuda"]},
        "test": {"jobs_default": 16, "serial_labels": ["gpu"]},
    }
)


@pytest.fixture(autouse=True)
def _server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_mod, "record_tool_invocation", lambda inv: None)
    config = McpServerConfig(name="cppdev", tools_allowlist=["cpp.build", "cpp.test"])
    dispatch_mod.init(config, _TUNING)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "CMakePresets.json").write_text(
        '{"version": 3, "configurePresets": ['
        '{"name": "default", "binaryDir": "${sourceDir}/build"},'
        '{"name": "cuda", "inherits": "default", "binaryDir": "${sourceDir}/build-cuda"}]}',
        encoding="utf-8",
    )
    (tmp_path / "build-cuda").mkdir()
    return tmp_path


def _empty_diagnostics() -> DiagnosticsReport:
    return DiagnosticsReport(summary=DiagnosticsSummary(errors=0, warnings=0))


def test_cpp_build_passes_the_configured_bounds(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_build(request: Any, **kwargs: Any) -> BuildReport:
        seen.update(kwargs, request=request)
        return BuildReport(ok=True, build_dir="x", duration_ms=0, diagnostics=_empty_diagnostics())

    monkeypatch.setattr(build_tool, "run_build", fake_build)

    build_tool.build(root=str(project), target="quantModeling_tests")

    assert seen["max_jobs"] == 24
    assert seen["niceness"] == 15
    assert seen["preferred_build_dirs"] == ["build-cuda"]
    assert seen["request"].preset is None


def test_cpp_test_resolves_build_cuda_and_passes_the_ctest_settings(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(request: Any, **kwargs: Any) -> TestReport:
        seen.update(kwargs, request=request)
        return TestReport(ok=True, total=0, passed=0, failed=0, skipped=0, crashed=0, duration_ms=0)

    monkeypatch.setattr(test_tool, "run_ctest", fake_run)

    test_tool.test(root=str(project), filter="^HestonTest\\.")

    assert seen["build_dir"] == project / "build-cuda"
    assert seen["request"].preset == "cuda"
    assert seen["jobs_default"] == 16
    assert seen["max_jobs"] == 24
    assert seen["serial_labels"] == ["gpu"]
    assert seen["niceness"] == 15
    assert seen["failure_output"] is True


def test_cpp_test_returns_the_failed_tests_output(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #105: `failure_outputs` was empty."""
    case = TestCaseResult(name="GpuRisksTest.Slv", status="failed", duration_ms=1)

    def fake_run(request: Any, **kwargs: Any) -> TestReport:
        return TestReport(
            ok=False, total=1, passed=0, failed=1, skipped=0, crashed=0, duration_ms=0,
            cases=[case], failure_outputs={case.name: "Which is: 8"},
        )  # fmt: skip

    monkeypatch.setattr(test_tool, "run_ctest", fake_run)

    data = test_tool.test(root=str(project))["data"]

    assert data["failure_outputs"] == {"GpuRisksTest.Slv": "Which is: 8"}
    assert Path(data["log_path"]).is_relative_to(project / "build-cuda" / "cppdev" / "logs")


def test_preset_and_build_dir_are_optional_in_the_tool_schemas() -> None:
    config = McpServerConfig(name="cppdev", tools_allowlist=["cpp.build", "cpp.test"])
    tools = {t.name: t for t in asyncio.run(build_server(config, _TUNING).list_tools())}

    assert "preset" not in tools["cpp.build"].input_schema.get("required", [])
    test_required = tools["cpp.test"].input_schema.get("required", [])
    assert "preset" not in test_required
    assert "build_dir" not in test_required
    assert "exclude_label" in tools["cpp.test"].input_schema["properties"]
