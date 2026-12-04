"""`cuda.build` (issue #99) on a real CMake project with a CUDA preset: nvcc's errors come
back whole, through Ninja and CMake, with the build's bounds applied."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from cppdev.build import configure
from cppdev.cuda.build import cuda_build
from cppdev.errors import ProjectDiscoveryError
from cppdev.schemas import BuildRequest, ConfigureRequest

needs_cuda = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("cmake", "ninja", "nvcc", "g++-13")),
    reason="needs cmake, ninja, nvcc and g++-13 (nvcc 12.4's newest host compiler)",
)

_GOOD = """
__global__ void scale(double* y, double a) { y[threadIdx.x] *= a; }
void launch(double* y) { scale<<<1, 32>>>(y, 2.0); }
"""

# The call is dependent: nvcc reports it at the instantiation, from the launch on line 4.
_BAD = """
template <typename T> __global__ void k(T* y) { y[threadIdx.x] = undefined_helper(y); }
template <typename T> __global__ void w(T* y) { int unused = 1; y[0] = 0; }
void launch(double* y) { k<<<1, 1>>>(y); w<<<1, 1>>>(y); }
"""


def _project(root: Path, source: str) -> Path:
    (root / "src").mkdir()
    (root / "src" / "kernels.cu").write_text(source, encoding="utf-8")
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(fixture LANGUAGES CXX)\n"
        "option(WITH_CUDA OFF)\n"
        "if(WITH_CUDA)\n"
        "  enable_language(CUDA)\n"
        "  add_library(kernels STATIC src/kernels.cu)\n"
        "endif()\n",
        encoding="utf-8",
    )
    presets = {
        "version": 3,
        "configurePresets": [
            {"name": "dev", "generator": "Ninja", "binaryDir": "${sourceDir}/build"},
            {
                "name": "cuda",
                "generator": "Ninja",
                "binaryDir": "${sourceDir}/build-cuda",
                "cacheVariables": {
                    "WITH_CUDA": "ON",
                    "CMAKE_CUDA_ARCHITECTURES": "70",
                    "CMAKE_CUDA_HOST_COMPILER": "g++-13",
                },
            },
        ],
    }
    (root / "CMakePresets.json").write_text(json.dumps(presets), encoding="utf-8")
    return root


@pytest.mark.skipif(not shutil.which("cmake") or not shutil.which("ninja"), reason="needs cmake")
def test_a_tree_without_a_cuda_compiler_is_refused(tmp_path: Path) -> None:
    root = _project(tmp_path, _GOOD)
    configure(ConfigureRequest(preset="dev"), root=root)

    with pytest.raises(ProjectDiscoveryError, match="configure the CUDA preset 'cuda'"):
        cuda_build(BuildRequest(preset="dev"), root=root, cuda_preset="cuda")


@needs_cuda
def test_a_clean_build_reports_the_architectures_and_the_bounds(tmp_path: Path) -> None:
    root = _project(tmp_path, _GOOD)
    configure(ConfigureRequest(preset="cuda"), root=root)

    report = cuda_build(BuildRequest(), root=root, cuda_preset="cuda", max_jobs=4, niceness=15)

    assert report.ok is True
    assert report.preset == "cuda"
    assert report.build_dir == str(root / "build-cuda")
    assert (report.jobs, report.nice) == (4, 15)
    assert report.cuda_architectures == "70"
    assert report.cuda_compiler is not None and report.cuda_compiler.endswith("nvcc")
    assert report.diagnostics.summary.errors == 0


@needs_cuda
def test_nvcc_errors_come_back_with_where_the_template_was_instantiated(tmp_path: Path) -> None:
    root = _project(tmp_path, _BAD)
    configure(ConfigureRequest(preset="cuda"), root=root)

    report = cuda_build(BuildRequest(), root=root, cuda_preset="cuda", max_jobs=4, niceness=15)

    assert report.ok is False
    diagnostics = report.diagnostics
    (error,) = diagnostics.errors
    assert (error.file, error.line, error.column) == ("src/kernels.cu", 2, None)
    assert 'identifier "undefined_helper" is undefined' in error.message
    (origin,) = error.related
    assert (origin.file, origin.line) == ("src/kernels.cu", 4)
    assert origin.note.startswith("instantiated from here")
    assert diagnostics.summary.first_error_file == "src/kernels.cu"
    assert any("kernels.cu" in step for step in diagnostics.failed_steps)
    assert diagnostics.unparsed_output is None  # the error was understood
