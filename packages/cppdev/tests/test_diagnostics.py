from __future__ import annotations

from pathlib import Path

from cppdev.diagnostics import attach_unparsed_output, parse_compiler_output
from cppdev.schemas import DiagnosticsReport

FIXTURES = Path(__file__).parent / "fixtures"


def test_gcc_template_instantiation_trace_is_folded_to_a_counter() -> None:
    raw = (FIXTURES / "gcc_template_trace.txt").read_text(encoding="utf-8")

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert report.summary.errors == 1
    assert len(report.errors) == 1
    diagnostic = report.errors[0]
    assert diagnostic.severity == "error"
    assert diagnostic.file == "include/quantModeling/utils/vector_ops.hpp"
    assert diagnostic.line == 15
    assert diagnostic.column == 12
    # two folded lines: "In instantiation of..." + "required from here"
    assert diagnostic.template_trace_omitted == 2


def test_clang_candidate_notes_are_kept_but_instantiation_note_is_folded() -> None:
    raw = (FIXTURES / "clang_candidate_notes.txt").read_text(encoding="utf-8")

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert report.summary.errors == 1
    diagnostic = report.errors[0]
    assert len(diagnostic.related) == 2
    assert diagnostic.related[0].note.startswith("candidate function not viable")
    assert diagnostic.template_trace_omitted == 1


def test_massive_template_trace_still_produces_a_single_condensed_diagnostic() -> None:
    trace_lines = "\n".join(f"prog.cpp:{n}:1:   required from here" for n in range(200))
    raw = trace_lines + "\nprog.cpp:5:9: error: static assertion failed\n"

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert len(report.errors) == 1
    assert report.errors[0].template_trace_omitted == 200


def test_same_diagnostic_across_translation_units_is_deduplicated() -> None:
    block = "include/shared.hpp:10:3: warning: unused variable 'x' [-Wunused-variable]\n"
    raw = block * 12

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert report.summary.warnings == 1
    assert len(report.warnings) == 1
    assert report.warnings[0].occurrences == 12


def test_warnings_are_truncated_beyond_the_configured_max_but_errors_never_are() -> None:
    warnings = "\n".join(
        f"src/f{n}.cpp:{n}:1: warning: unused variable 'v{n}' [-Wunused-variable]"
        for n in range(30)
    )
    raw = warnings + "\nsrc/main.cpp:1:1: error: expected ';' before '}' token\n"

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"), max_warnings=20)

    assert report.summary.errors == 1
    assert report.summary.warnings == 30
    assert len(report.errors) == 1
    assert len(report.warnings) == 20
    assert report.truncated_diagnostics == 10


def test_first_error_is_reported_in_the_summary() -> None:
    raw = (
        "src/a.cpp:1:1: warning: unused variable 'x'\n"
        "src/b.cpp:2:2: error: undeclared identifier 'y'\n"
        "src/c.cpp:3:3: error: undeclared identifier 'z'\n"
    )

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert report.summary.first_error_file == "src/b.cpp"
    assert report.summary.first_error_line == 2


def test_absolute_workspace_paths_are_relativized() -> None:
    raw = "/workspace/src/main.cpp:1:1: error: expected ';' before '}' token\n"

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert report.errors[0].file == "src/main.cpp"


def test_absolute_system_header_paths_are_left_as_is_not_a_host_leak() -> None:
    raw = "/usr/include/c++/14/vector:100:1: error: static assertion failed\n"

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert report.errors[0].file == "/usr/include/c++/14/vector"


# nvcc 12.4 (cudafe++, ptxas, nvlink), captured on the server and placed under /workspace.


def _nvcc_report() -> DiagnosticsReport:
    raw = (FIXTURES / "nvcc_errors.txt").read_text(encoding="utf-8")
    return parse_compiler_output(raw, workspace_root=Path("/workspace"))


def test_nvcc_errors_are_parsed_without_a_column() -> None:
    report = _nvcc_report()

    assert report.summary.errors == 3
    first = report.errors[0]
    assert (first.file, first.line, first.column) == ("include/gpu/helper.cuh", 1, None)
    assert first.message == 'class "S" has no member "missing_member"'
    assert report.summary.first_error_file == "include/gpu/helper.cuh"


def test_an_nvcc_template_error_points_back_to_the_callers_line() -> None:
    first = _nvcc_report().errors[0]

    (origin,) = first.related
    assert (origin.file, origin.line) == ("src/gpu/kernels.cu", 4)
    assert "void kern(T *) [with T=S]" in origin.note
    assert first.template_trace_omitted == 1


def test_a_single_instantiation_in_the_same_file_names_no_file() -> None:
    """nvcc 12.4 writes `at line 4`, without `of <file>`, when the caller is in the file
    of the error."""
    raw = (
        '/workspace/src/gpu/k.cu(2): error: identifier "undefined_helper" is undefined\n'
        "      void k(T* y) { y[threadIdx.x] = undefined_helper(y); }\n"
        "                                      ^\n"
        '          detected during instantiation of "void k(T *) [with T=double]" at line 4\n'
    )

    (error,) = parse_compiler_output(raw, workspace_root=Path("/workspace")).errors

    (origin,) = error.related
    assert (origin.file, origin.line) == ("src/gpu/k.cu", 4)
    assert error.template_trace_omitted == 0


def test_an_nvcc_message_keeps_its_continuation_lines_and_its_candidates() -> None:
    overload = _nvcc_report().errors[1]

    assert overload.message == (
        'no instance of overloaded function "f" matches the argument list '
        "argument types are: (int, int, int)"
    )
    assert [(r.file, r.line) for r in overload.related] == [
        ("src/gpu/kernels.cu", 8),
        ("src/gpu/kernels.cu", 7),
    ]
    assert "void k(double" not in overload.message  # the quoted source line is dropped


def test_an_nvcc_error_with_no_source_line_is_kept_whole() -> None:
    host_call = _nvcc_report().errors[2]

    assert host_call.line == 12
    assert host_call.message.startswith('calling a __host__ function("host_only()")')
    assert host_call.related == []


def test_nvcc_warnings_carry_their_number_and_are_deduplicated() -> None:
    report = _nvcc_report()

    nvcc_warning, host_warning = report.warnings
    assert nvcc_warning.code == "177-D"
    assert nvcc_warning.occurrences == 2  # nvcc warns once per compilation pass
    # the host compiler's own warnings keep gcc's shape, column included
    assert (host_warning.file, host_warning.line, host_warning.column) == (
        "src/gpu/kernels.cu",
        14,
        12,
    )


def test_ninja_failed_steps_are_listed_relative_to_the_workspace() -> None:
    assert _nvcc_report().failed_steps == ["CMakeFiles/quantModeling.dir/src/gpu/kernels.cu.o"]


def test_ptxas_nvlink_nvcc_and_linker_errors_have_a_tool_and_no_location() -> None:
    raw = (FIXTURES / "nvcc_device_link.txt").read_text(encoding="utf-8")

    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    assert [(d.tool, d.file, d.line) for d in report.errors] == [
        ("ptxas", None, None),
        ("nvlink", None, None),
        ("nvcc", None, None),
        ("ld", None, None),
        ("ld", None, None),
    ]
    assert report.errors[0].message.startswith("Entry function '_Z3bigPd' uses too much")
    assert report.errors[3].message == (
        "main.cpp:(.text.startup+0x1c): undefined reference to `quantModeling::missing()'"
    )
    assert report.errors[4].message.startswith("cannot find -lnosuchlib")
    (spill,) = report.warnings
    assert spill.tool == "ptxas"
    assert "8804 bytes spill stores" in spill.message
    assert report.failed_steps == ["CMakeFiles/big.dir/big.cu.o", "ext", "qm_cli"]


def test_an_unrecognised_failure_keeps_the_tail_of_its_output() -> None:
    raw = "\n".join(f"/workspace/step {n}" for n in range(60)) + "\nsomething went wrong\n"
    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))

    attach_unparsed_output(report, raw, failed=True, workspace_root=Path("/workspace"))

    assert report.unparsed_output is not None
    kept = report.unparsed_output.splitlines()
    assert len(kept) == 40
    assert kept[-1] == "something went wrong"
    assert kept[0] == "step 21"


def test_a_failure_with_parsed_errors_or_a_success_keeps_no_raw_output() -> None:
    raw = "src/a.cpp:1:1: error: boom\n"
    report = parse_compiler_output(raw, workspace_root=Path("/workspace"))
    attach_unparsed_output(report, raw, failed=True, workspace_root=Path("/workspace"))
    assert report.unparsed_output is None

    ok = parse_compiler_output("noise\n", workspace_root=Path("/workspace"))
    attach_unparsed_output(ok, "noise\n", failed=False, workspace_root=Path("/workspace"))
    assert ok.unparsed_output is None
