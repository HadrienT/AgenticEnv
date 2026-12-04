"""`cuda.resources` (issue #99). Fixtures are real nvcc 12.4 / cuobjdump output for
`cuda/k.cu`-like kernels: `capped` is `__launch_bounds__(256, 4)` and spills, `plain` is
`__launch_bounds__(128)`, `nobounds` has none."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from corelib.errors import NotFoundError, ValidationError
from cppdev.cuda.names import strip_parameters
from cppdev.cuda.resources import (
    blocks_per_sm_by_registers,
    compare_kernels,
    kernel_resources,
    parse_elf_info,
    parse_ptxas_spills,
    parse_resource_usage,
    resource_usage_command,
)
from cppdev.cuda.schemas import KernelResources
from cppdev.errors import ToolRunError

FIXTURES = Path(__file__).parent / "fixtures" / "cuda"

_KERNEL_SOURCE = """
__global__ void __launch_bounds__(256, 4) capped(const double* in, double* out, int n) {
  double acc[40];
  for (int i = 0; i < 40; ++i) acc[i] = in[threadIdx.x + i * n];
  double s = 0;
  for (int k = 0; k < 40; ++k) for (int i = 0; i < 40; ++i) s += acc[i] * acc[(i * k) % 40];
  out[threadIdx.x] = s;
}
__global__ void __launch_bounds__(128) plain(double* out) { out[threadIdx.x] = 1.0; }
__global__ void nobounds(double* out) { out[threadIdx.x] = 2.0; }
"""

needs_nvcc = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("nvcc", "cuobjdump")), reason="CUDA toolkit not installed"
)


def test_resource_usage_lists_each_kernel_with_its_architecture() -> None:
    raws = parse_resource_usage((FIXTURES / "k_resource_usage.txt").read_text())

    usage = {raw.mangled: (raw.arch, raw.usage) for raw in raws}
    assert usage["_Z6cappedPKdPdi"] == (
        "sm_70",
        {"REG": 64, "STACK": 8976, "SHARED": 0, "LOCAL": 0},
    )
    assert usage["_Z8noboundsPd"][1]["REG"] == 8


def test_elf_info_gives_the_register_cap_and_the_launch_bounds() -> None:
    info = parse_elf_info((FIXTURES / "k_elf.txt").read_text())

    assert info[("sm_70", "_Z6cappedPKdPdi")] == {"maxreg": 64, "max_threads": 256}
    assert info[("sm_70", "_Z5plainPd")] == {"maxreg": 255, "max_threads": 128}
    assert info[("sm_70", "_Z8noboundsPd")] == {"maxreg": 255}


@pytest.mark.parametrize(
    ("registers", "threads", "arch", "expected"),
    [
        (128, 256, "sm_70", 2),  # quant-modeling's logical_block_kernel
        (64, 256, "sm_70", 4),  # __launch_bounds__(256, 4): the 64-register entry
        (16, 256, "sm_70", 16),  # ncu's "Block Limit Registers" for the same launch
        (255, 256, "sm_70", 1),
        (65, 256, "sm_70", 3),  # one register past 64 loses a block
        (32, 256, "sm_86", 8),
        (32, 256, "sm_60", None),  # outside 7.0-9.0: not computed
        (32, 256, None, None),
    ],
)
def test_blocks_per_sm_by_registers(
    registers: int, threads: int, arch: str | None, expected: int | None
) -> None:
    assert blocks_per_sm_by_registers(registers, threads, arch) == expected


def test_ptxas_spills_are_read_per_kernel() -> None:
    spills, notes = parse_ptxas_spills((FIXTURES / "k_ptxas.txt").read_text())

    assert spills[("sm_70", "_Z6cappedPKdPdi")] == (8804, 18972)
    assert spills[("sm_70", "_Z5plainPd")] == (0, 0)
    assert notes == []


def test_ptxas_spills_of_quant_modelings_script_kernels() -> None:
    spills, _ = parse_ptxas_spills((FIXTURES / "script_ptxas_excerpt.txt").read_text())

    spilling = {name: s for (_, name), s in spills.items() if s != (0, 0)}
    dual32 = next(s for name, s in spilling.items() if "DualStatsILi32" in name)
    assert dual32 == (9272, 10352)


def test_a_device_function_that_spills_is_reported_as_a_note() -> None:
    text = (
        "ptxas info    : Function properties for helper\n"
        "    16 bytes stack frame, 8 bytes spill stores, 8 bytes spill loads\n"
        "ptxas info    : Compiling entry function '_Z1kv' for 'sm_70'\n"
        "ptxas info    : Function properties for _Z1kv\n"
        "    0 bytes stack frame, 0 bytes spill stores, 0 bytes spill loads\n"
    )

    spills, notes = parse_ptxas_spills(text)

    assert spills == {("sm_70", "_Z1kv"): (0, 0)}
    assert notes == ["helper: 8 bytes spill stores, 8 loads"]


def test_the_resource_run_rewrites_the_output_and_drops_dependency_files(tmp_path: Path) -> None:
    entry = {
        "directory": "/b",
        "file": "/s/a.cu",
        "command": (
            '/usr/bin/nvcc -ccbin=/usr/bin/g++-13 -O3 "--generate-code=arch=compute_70,'
            'code=[compute_70,sm_70]" -MD -MT a.o -MF a.o.d -x cu -c /s/a.cu -o a.o'
        ),
    }

    command = resource_usage_command(entry, tmp_path / "out.o")

    assert command[0] == "/usr/bin/nvcc"
    assert command[-1] == "--resource-usage"
    assert command[command.index("-o") + 1] == str(tmp_path / "out.o")
    assert command.count("-o") == 1
    assert not {"-MD", "-MT", "-MF", "a.o.d", "a.o"} & set(command)
    assert "--generate-code=arch=compute_70,code=[compute_70,sm_70]" in command


def test_a_file_not_compiled_by_nvcc_is_refused(tmp_path: Path) -> None:
    entry = {"directory": "/b", "file": "/s/a.cpp", "arguments": ["/usr/bin/g++", "-c", "a.cpp"]}

    with pytest.raises(ToolRunError, match="not compiled by nvcc"):
        resource_usage_command(entry, tmp_path / "out.o")


def test_strip_parameters_keeps_template_arguments() -> None:
    name = (
        "void quantModeling::gpu::detail::logical_block_kernel<quantModeling::mc::VanillaStats, "
        "quantModeling::mc::VanillaSobolUnit<(quantModeling::OptionType)1, (bool)0>>"
        "(unsigned long, unsigned long, unsigned long, T2, T1 *)"
    )

    assert strip_parameters(name) == (
        "quantModeling::gpu::detail::logical_block_kernel<quantModeling::mc::VanillaStats, "
        "quantModeling::mc::VanillaSobolUnit<(quantModeling::OptionType)1, (bool)0>>"
    )
    assert strip_parameters("qm_script_plain_r64") == "qm_script_plain_r64"
    assert strip_parameters("big(double *)") == "big"


def _kernel(name: str, **fields: object) -> KernelResources:
    base: dict[str, object] = {"name": name, "arch": "sm_70", "registers": 64}
    return KernelResources.model_validate({**base, **fields})


def test_comparison_flags_registers_occupancy_spills_and_cap() -> None:
    reference = [
        _kernel(
            "a", blocks_per_sm_by_registers=4, spill_store_bytes=0, register_cap=64
        ).model_dump(),
        _kernel("b", spill_store_bytes=100).model_dump(),
        _kernel("gone").model_dump(),
    ]
    now = [
        _kernel("a", registers=72, blocks_per_sm_by_registers=3, spill_store_bytes=32),
        _kernel("b", spill_store_bytes=100),
        _kernel("new"),
    ]

    changed, added, removed = compare_kernels(now, reference)

    (a,) = changed
    assert a.name == "a"
    assert a.changes["registers"] == [64, 72]
    assert set(a.flags) == {"more_registers", "occupancy_down", "new_spills", "cap_changed"}
    assert added == ["new"]
    assert removed == ["gone"]


def test_a_binary_run_does_not_report_spills_as_gone() -> None:
    """A binary records no spills: comparing it with a source run must not say they moved."""
    reference = [_kernel("a", spill_store_bytes=500, spill_load_bytes=500).model_dump()]

    changed, _, _ = compare_kernels([_kernel("a")], reference)

    assert changed == []


def test_exactly_one_of_binary_or_source(tmp_path: Path) -> None:
    common = {
        "root": tmp_path,
        "build_dir": tmp_path,
        "kernel_filter": None,
        "compare_to": None,
        "save_as": None,
        "state_dir": "cppdev",
        "timeout_s": 60,
        "niceness": None,
    }
    with pytest.raises(ValidationError):
        kernel_resources(binary=None, source=None, **common)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        kernel_resources(binary="a", source="b.cu", **common)  # type: ignore[arg-type]
    with pytest.raises(NotFoundError, match="build it first"):
        kernel_resources(binary="missing.o", source=None, **common)  # type: ignore[arg-type]


@pytest.fixture
def cuda_project(tmp_path: Path) -> Path:
    """`k.cu` compiled the way CMake would, with a compile_commands.json entry."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "k.cu").write_text(_KERNEL_SOURCE, encoding="utf-8")
    build = tmp_path / "build"
    build.mkdir()
    command = ["nvcc", "-arch=sm_70", "-x", "cu", "-c", str(tmp_path / "src" / "k.cu"), "-o", "k.o"]
    (build / "compile_commands.json").write_text(
        json.dumps(
            [
                {
                    "directory": str(build),
                    "file": str(tmp_path / "src" / "k.cu"),
                    "arguments": command,
                }
            ]
        ),
        encoding="utf-8",
    )
    subprocess.run(command, cwd=build, check=True, capture_output=True)  # noqa: S603
    return tmp_path


@needs_nvcc
def test_a_real_binary_shows_the_cap_and_a_source_run_the_spills(cuda_project: Path) -> None:
    build = cuda_project / "build"
    common = {
        "root": cuda_project,
        "build_dir": build,
        "kernel_filter": None,
        "state_dir": "cppdev",
        "timeout_s": 300,
        "niceness": 15,
    }

    binary = kernel_resources(binary="k.o", source=None, compare_to=None, save_as="b", **common)
    source = kernel_resources(
        binary=None, source="src/k.cu", compare_to="b", save_as=None, **common
    )

    capped = next(k for k in binary.kernels if k.name == "capped")
    assert (capped.registers, capped.register_cap, capped.max_threads_per_block) == (64, 64, 256)
    assert capped.blocks_per_sm_by_registers == 4
    assert capped.spill_store_bytes is None
    assert set(capped.flags) == {"at_register_cap", "stack_frame"}
    plain = next(k for k in binary.kernels if k.name == "plain")
    assert plain.flags == [] and plain.register_cap is None

    capped_src = next(k for k in source.kernels if k.name == "capped")
    assert capped_src.spill_store_bytes is not None and capped_src.spill_store_bytes > 0
    assert "spills" in capped_src.flags
    assert source.mode == "source" and source.path == "src/k.cu"
    assert source.changed == []  # same kernels; spills unknown on the binary side
    assert (source.added, source.removed) == ([], [])
    assert source.note is not None and "reference 'b' covers build/k.o" in source.note
    assert (build / "cppdev" / "references" / "resources" / "b.json").is_file()
    assert not (build / "resources.o").exists()  # the scratch object never lands in the tree


@needs_nvcc
def test_a_kernel_filter_that_matches_nothing_says_so(cuda_project: Path) -> None:
    report = kernel_resources(
        root=cuda_project,
        build_dir=cuda_project / "build",
        binary="k.o",
        source=None,
        kernel_filter="^nothing$",
        compare_to=None,
        save_as=None,
        state_dir="cppdev",
        timeout_s=60,
        niceness=None,
    )

    assert report.kernels == []
    assert report.note is not None and "matches" in report.note


@needs_nvcc
def test_a_reference_of_the_same_scope_lists_added_and_removed_kernels(
    cuda_project: Path,
) -> None:
    common: dict[str, object] = {
        "root": cuda_project,
        "build_dir": cuda_project / "build",
        "binary": "k.o",
        "source": None,
        "state_dir": "cppdev",
        "timeout_s": 60,
        "niceness": None,
    }
    kernel_resources(kernel_filter="capped|plain", compare_to=None, save_as="two", **common)  # type: ignore[arg-type]

    same = kernel_resources(kernel_filter="capped|plain", compare_to="two", save_as=None, **common)  # type: ignore[arg-type]
    wider = kernel_resources(kernel_filter=None, compare_to="two", save_as=None, **common)  # type: ignore[arg-type]

    assert (same.added, same.removed, same.note) == ([], [], None)
    assert wider.added == []  # nobounds was outside the reference's filter, not added
    assert wider.note is not None and "kernels matching 'capped|plain'" in wider.note
    assert "only the 2 kernel(s) in both runs" in wider.note
