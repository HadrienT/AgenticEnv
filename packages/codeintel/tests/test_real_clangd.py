"""Against a real `clangd`: a fresh process, as every tool call starts, must answer from its
whole index. Before `wait_for_index`, a fresh clangd on quant-modeling's warm index returned
1 reference to `IModel` out of 12 and 0 implementations out of 8, with no error.

Skipped when `clangd` is not on PATH (CI installs it).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from codeintel.client import ClangdOptions
from codeintel.find_symbol import find_symbol
from codeintel.implementations import implementations
from codeintel.references import references
from codeintel.schemas import (
    FindSymbolRequest,
    ImplementationsRequest,
    ReferencesRequest,
    SignatureRequest,
)
from codeintel.signature import signature

pytestmark = pytest.mark.skipif(shutil.which("clangd") is None, reason="clangd not on PATH")

_CALLERS = 40  # enough translation units that loading the index is not instantaneous
_SHAPES = ("Circle", "Square", "Triangle")
_OPTIONS = ClangdOptions(jobs=4, index_wait_s=60.0, begin_grace_s=10.0)

_HEADER = """#pragma once

struct Shape
{
    virtual ~Shape() = default;
    virtual double area() const = 0;
};

/// Sum of one shape's area.
double total_area(const Shape &s);
"""


def _caller(i: int) -> str:
    shape = _SHAPES[i % len(_SHAPES)]
    return f'#include "shapes.hpp"\n#include "{shape.lower()}.hpp"\n\n' + (
        f"double use_{i}()\n{{\n    {shape} s;\n    return total_area(s);\n}}\n"
    )


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("shapes")
    include, src, build = root / "include", root / "src", root / "build"
    for d in (include, src, build):
        d.mkdir()
    (include / "shapes.hpp").write_text(_HEADER, encoding="utf-8")
    for shape in _SHAPES:
        (include / f"{shape.lower()}.hpp").write_text(
            f'#pragma once\n#include "shapes.hpp"\n\nstruct {shape} : Shape\n{{\n'
            f"    double area() const override {{ return 1.0; }}\n}};\n",
            encoding="utf-8",
        )
    (src / "total.cpp").write_text(
        '#include "shapes.hpp"\n\ndouble total_area(const Shape &s) { return s.area(); }\n',
        encoding="utf-8",
    )
    for i in range(_CALLERS):
        (src / f"use_{i}.cpp").write_text(_caller(i), encoding="utf-8")
    entries = [
        {
            "directory": str(build),
            "file": str(path),
            "arguments": ["c++", "-std=c++20", f"-I{include}", "-c", str(path)],
        }
        for path in sorted(src.glob("*.cpp"))
    ]
    (build / "compile_commands.json").write_text(json.dumps(entries), encoding="utf-8")
    return root


def _references(project: Path) -> tuple[int, bool | None]:
    report = references(
        # `total_area` on line 10 of shapes.hpp
        ReferencesRequest(file="include/shapes.hpp", line=10, column=8, max_results=1000),
        root=project,
        compile_commands_dir=project / "build",
        timeout_s=30.0,
        options=_OPTIONS,
    )
    return report.total_found, report.index.complete


def test_cold_then_warm_index_answers_every_reference(project: Path) -> None:
    # First call: no index on disk; the wait covers clangd building it.
    assert _references(project) == (_CALLERS, True)
    # A fresh clangd on the index it just persisted: the race this guards against.
    assert _references(project) == (_CALLERS, True)


def test_every_implementation_from_a_fresh_clangd(project: Path) -> None:
    _references(project)  # index built
    report = implementations(
        ImplementationsRequest(file="include/shapes.hpp", line=3, column=8),
        root=project,
        compile_commands_dir=project / "build",
        timeout_s=30.0,
        options=_OPTIONS,
    )
    assert report.index.complete is True
    assert sorted(m.name for m in report.implementations) == sorted(_SHAPES)


def test_find_symbol_with_no_file_open(project: Path) -> None:
    _references(project)
    report = find_symbol(
        FindSymbolRequest(query="total_area"),
        root=project,
        compile_commands_dir=project / "build",
        timeout_s=30.0,
        options=_OPTIONS,
    )
    assert report.index.complete is True, report.matches
    # workspace/symbol points at the definition when the index has one.
    assert any(
        m.name == "total_area" and m.location.file == "src/total.cpp" for m in report.matches
    )


def test_an_edited_file_is_reindexed_before_the_answer(project: Path) -> None:
    _references(project)
    edited = project / "src" / "use_0.cpp"
    original = edited.read_text(encoding="utf-8")
    edited.write_text(
        original + "\ndouble use_0_again()\n{\n    Circle c;\n    return total_area(c);\n}\n",
        encoding="utf-8",
    )
    try:
        assert _references(project) == (_CALLERS + 1, True)
    finally:
        edited.write_text(original, encoding="utf-8")
    assert _references(project) == (_CALLERS, True)


def test_signature_comes_from_the_declaration_block(project: Path) -> None:
    report = signature(
        SignatureRequest(file="src/use_1.cpp", line=7, column=12),
        root=project,
        compile_commands_dir=project / "build",
        timeout_s=30.0,
        options=_OPTIONS,
    )
    assert report.signature == "double total_area(const Shape &s)"
    assert report.documentation is not None and "Sum of one shape's area." in report.documentation
