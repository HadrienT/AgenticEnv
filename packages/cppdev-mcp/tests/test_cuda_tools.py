"""The `cuda.*` tools (issue #99) apply configs/cppdev.yaml: the CUDA tree, the build's
nice and cap, the GPU lock and the per-tool settings reach the cppdev functions."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from corelib.config import repo_root
from cppdev.config import CppdevConfig
from cppdev_mcp.schemas import McpServerConfig
from cppdev_mcp.server import build_server
from cppdev_mcp.tools import cuda as cuda_tool
from cppdev_mcp.tools import dispatch as dispatch_mod
from mcp.server.mcpserver.exceptions import ToolError

_CUDA_TOOLS = [
    "cuda.build",
    "cuda.resources",
    "cuda.test",
    "cuda.sanitize",
    "cuda.profile",
    "cuda.kernel_metrics",
    "cuda.bench",
]


def _shipped_tuning() -> CppdevConfig:
    path = repo_root() / "configs" / "cppdev.yaml"
    return CppdevConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def _shipped_server() -> McpServerConfig:
    path = repo_root() / "configs" / "mcp" / "cppdev.yaml"
    return McpServerConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


@pytest.fixture(autouse=True)
def _server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_mod, "record_tool_invocation", lambda inv: None)
    dispatch_mod.init(_shipped_server(), _shipped_tuning())


def _configure(build_dir: Path, *, cuda: bool) -> None:
    build_dir.mkdir()
    compiler = "/usr/bin/nvcc" if cuda else "CMAKE_CUDA_COMPILER-NOTFOUND"
    (build_dir / "CMakeCache.txt").write_text(
        f"CMAKE_CUDA_COMPILER:FILEPATH={compiler}\nCMAKE_CUDA_ARCHITECTURES:STRING=70\n",
        encoding="utf-8",
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """quant-modeling's layout: a `default` CPU tree and a `cuda` tree in build-cuda/."""
    (tmp_path / "CMakePresets.json").write_text(
        '{"version": 3, "configurePresets": ['
        '{"name": "default", "binaryDir": "${sourceDir}/build"},'
        '{"name": "cuda", "inherits": "default", "binaryDir": "${sourceDir}/build-cuda"}]}',
        encoding="utf-8",
    )
    _configure(tmp_path / "build", cuda=False)
    _configure(tmp_path / "build-cuda", cuda=True)
    return tmp_path


class _Report:
    def model_dump(self, **_: Any) -> dict[str, Any]:
        return {"ok": True}


def _capture(monkeypatch: pytest.MonkeyPatch, name: str) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(*args: Any, **kwargs: Any) -> _Report:
        seen.update(kwargs, args=args)
        return _Report()

    monkeypatch.setattr(cuda_tool, name, fake)
    return seen


def test_every_cuda_tool_is_allowlisted_with_a_timeout_of_its_own() -> None:
    server = _shipped_server()

    for tool in _CUDA_TOOLS:
        assert tool in server.tools_allowlist
        assert server.per_tool_timeout_s[tool] >= 600


def test_the_tools_are_served_with_root_as_their_only_required_argument() -> None:
    tools = {
        t.name: t
        for t in asyncio.run(build_server(_shipped_server(), _shipped_tuning()).list_tools())
    }

    for name in _CUDA_TOOLS:
        assert name in tools
        required = set(tools[name].input_schema.get("required", []))
        assert "root" in required and "preset" not in required
    assert set(tools["cuda.profile"].input_schema["required"]) == {"root", "binary"}
    assert set(tools["cuda.kernel_metrics"].input_schema["required"]) == {
        "root",
        "binary",
        "kernel",
    }
    assert tools["cuda.sanitize"].input_schema["properties"]["tool"]["enum"] == [
        "memcheck",
        "racecheck",
        "initcheck",
        "synccheck",
    ]


def test_cuda_build_uses_the_cuda_preset_and_the_build_bounds(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture(monkeypatch, "cuda_build")

    result = asyncio.run(cuda_tool.build(root=str(project), target="quantModeling_gpu_tests"))

    assert result["ok"] is True
    (request,) = seen["args"]
    assert request.target == "quantModeling_gpu_tests"
    assert seen["cuda_preset"] == "cuda"
    assert (seen["max_jobs"], seen["niceness"]) == (24, 15)
    assert seen["timeout_s"] == 1800


def test_cuda_test_runs_the_gpu_label_on_build_cuda_with_the_gpu_checks(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture(monkeypatch, "run_gpu_tests")

    asyncio.run(cuda_tool.test(root=str(project), filter="^GpuVanillaTest\\."))

    assert seen["build_dir"] == project / "build-cuda"
    assert seen["preset"] == "cuda"
    assert (seen["label"], seen["filter"]) == ("gpu", "^GpuVanillaTest\\.")
    assert seen["expected_gpus"] == 2
    assert (seen["lock_file"], seen["lock_wait_s"]) == ("/tmp/cppdev-gpu.lock", 600)  # noqa: S108
    assert seen["niceness"] == 15
    assert seen["max_failure_output_bytes"] == 131072


def test_cuda_test_outlasts_a_cold_cache_suite_and_reports_progress(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #135: a cold-cache GPU suite took up to 1 h 03, the client gives up after 30
    silent minutes."""
    seen: dict[str, Any] = {}

    def slow_run(**kwargs: Any) -> _Report:
        seen.update(kwargs)
        time.sleep(0.25)
        return _Report()

    class _Ctx:
        messages: list[str | None] = []

        async def report_progress(
            self, progress: float, total: float | None = None, message: str | None = None
        ) -> None:
            self.messages.append(message)

    monkeypatch.setattr(cuda_tool, "run_gpu_tests", slow_run)
    monkeypatch.setattr(
        dispatch_mod, "_tuning", _shipped_tuning().model_copy(update={"heartbeat_s": 0.05})
    )

    result = asyncio.run(cuda_tool.test(root=str(project), ctx=_Ctx()))  # type: ignore[arg-type]

    assert result["ok"] is True
    assert seen["timeout_s"] > 63 * 60
    assert len(_Ctx.messages) >= 2
    assert _Ctx.messages[0] == "GPU tests running for 0 min 00 s"


def test_the_context_is_not_an_argument_the_model_sees() -> None:
    tools = asyncio.run(build_server(_shipped_server(), _shipped_tuning()).list_tools())

    assert [t.name for t in tools if "ctx" in t.input_schema["properties"]] == []


def test_cuda_sanitize_defaults_to_the_gpu_test_binary(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture(monkeypatch, "run_sanitizer")

    asyncio.run(
        cuda_tool.sanitize(
            root=str(project), filter="GpuVanillaTest.MatchesCpuTwin", tool="racecheck"
        )
    )

    assert seen["binary"] == "quantModeling_gpu_tests"
    assert (seen["tool"], seen["gtest_filter"]) == ("racecheck", "GpuVanillaTest.MatchesCpuTwin")
    assert (seen["print_limit"], seen["max_tests"]) == (100, 10)
    assert seen["lock_file"] == "/tmp/cppdev-gpu.lock"  # noqa: S108


def test_cuda_profile_and_kernel_metrics_take_their_sections(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = _capture(monkeypatch, "profile_timeline")
    metrics = _capture(monkeypatch, "run_kernel_metrics")

    cuda_tool.profile(root=str(project), binary="qm_gpu_bench", args=["1e-3"])
    cuda_tool.kernel_metrics(root=str(project), binary="qm_gpu_bench", kernel="logical_block")
    launch_skip_default = metrics["launch_skip"]
    cuda_tool.kernel_metrics(
        root=str(project), binary="qm_gpu_bench", kernel="logical_block", launch_skip=0
    )

    assert profile["build_dir"] == project / "build-cuda"
    assert profile["top_kernels"] == 10
    assert profile["qdstrm_importer"].endswith("QdstrmImporter")
    assert launch_skip_default == 4
    assert metrics["launch_skip"] == 0  # the caller's 0 is not "unset"
    assert "MemoryWorkloadAnalysis" in metrics["sections"]


def test_cuda_bench_reuses_the_cpp_bench_thresholds(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture(monkeypatch, "run_benches")
    tuning = _shipped_tuning()

    asyncio.run(cuda_tool.bench(root=str(project), benches=["qm_script_jit_bench"], repeat=2))

    assert seen["busy_threshold_pct"] == tuning.bench.gpu_busy_threshold_pct
    assert seen["threshold_pct"] == tuning.bench.default_threshold_pct
    assert set(seen["specs"]) == {
        "qm_gpu_bench",
        "qm_gpu_vr_bench",
        "qm_gpu_risk_bench",
        "qm_gpu_exposure_bench",
        "qm_script_jit_bench",
    }
    assert (seen["benches"], seen["repeat"], seen["allow_busy"]) == (
        ["qm_script_jit_bench"],
        2,
        False,
    )


def test_a_preset_without_cuda_is_a_readable_tool_error(project: Path) -> None:
    with pytest.raises(ToolError, match="no CUDA compiler configured"):
        asyncio.run(cuda_tool.test(root=str(project), preset="default"))


def test_an_unconfigured_cuda_tree_says_which_preset_to_configure(tmp_path: Path) -> None:
    (tmp_path / "CMakePresets.json").write_text(
        '{"version": 3, "configurePresets": ['
        '{"name": "cuda", "binaryDir": "${sourceDir}/build-cuda"}]}',
        encoding="utf-8",
    )

    with pytest.raises(ToolError, match="run cpp.configure with preset 'cuda'"):
        asyncio.run(cuda_tool.bench(root=str(tmp_path)))
