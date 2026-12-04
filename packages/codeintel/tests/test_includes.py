from __future__ import annotations

from pathlib import Path

from codeintel.includes import build_includes
from codeintel.schemas import IncludesRequest


def _project(tmp_path: Path) -> Path:
    (tmp_path / "include").mkdir()
    (tmp_path / "include" / "bar.hpp").write_text("#pragma once\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "foo.cpp").write_text(
        '#include "../include/bar.hpp"\n#include <vector>\n', encoding="utf-8"
    )
    (tmp_path / "src" / "main.cpp").write_text('#include "foo.cpp"\n', encoding="utf-8")
    return tmp_path


def test_includes_direction_lists_direct_includes(tmp_path: Path) -> None:
    root = _project(tmp_path)
    report = build_includes(IncludesRequest(file="src/foo.cpp", direction="includes"), root=root)
    assert report.ok is True
    assert "include/bar.hpp" in report.edges
    assert "vector" in report.edges


def test_included_by_direction_finds_dependents(tmp_path: Path) -> None:
    root = _project(tmp_path)
    report = build_includes(IncludesRequest(file="src/foo.cpp", direction="included_by"), root=root)
    assert report.ok is True
    assert "src/main.cpp" in report.edges


def test_includes_max_results_truncates(tmp_path: Path) -> None:
    root = _project(tmp_path)
    report = build_includes(
        IncludesRequest(file="src/foo.cpp", direction="includes", max_results=1), root=root
    )
    assert len(report.edges) == 1
    assert report.truncated == 1


def _cdb_project(tmp_path: Path) -> Path:
    """`#include "lib/base.hpp"` resolves through `-I include`, as the compiler does it, not
    to whichever `base.hpp` a name search finds first."""
    root = tmp_path
    (root / "include" / "lib").mkdir(parents=True)
    (root / "include" / "lib" / "base.hpp").write_text("#pragma once\n", encoding="utf-8")
    (root / "include" / "lib" / "derived.hpp").write_text(
        '#pragma once\n#include "lib/base.hpp"\n#include <vector>\n', encoding="utf-8"
    )
    (root / "other").mkdir()
    (root / "other" / "base.hpp").write_text("#pragma once\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "use.cpp").write_text('#include "lib/derived.hpp"\n', encoding="utf-8")
    (root / "src" / "other.cpp").write_text('#include "../other/base.hpp"\n', encoding="utf-8")
    build = root / "build"
    build.mkdir()
    (build / "CMakeCache.txt").write_text("", encoding="utf-8")
    # A build tree's copy of a header that includes the project's: never an includer.
    (build / "_deps").mkdir()
    (build / "_deps" / "copy.hpp").write_text('#include "lib/base.hpp"\n', encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.h").write_text('#include "lib/base.hpp"\n', encoding="utf-8")
    import json

    (build / "compile_commands.json").write_text(
        json.dumps(
            [
                {
                    "directory": str(build),
                    "file": str(root / "src" / "use.cpp"),
                    "command": f"c++ -I../include -isystem /nonexistent -c {root}/src/use.cpp",
                }
            ]
        ),
        encoding="utf-8",
    )
    return root


def test_includes_resolve_through_the_compile_database(tmp_path: Path) -> None:
    root = _cdb_project(tmp_path)
    report = build_includes(
        IncludesRequest(file="include/lib/derived.hpp", direction="includes"),
        root=root,
        compile_commands_dir=root / "build",
    )
    assert report.edges == ["include/lib/base.hpp", "vector"]


def test_included_by_follows_real_resolution_and_skips_build_trees(tmp_path: Path) -> None:
    root = _cdb_project(tmp_path)
    report = build_includes(
        IncludesRequest(file="include/lib/base.hpp", direction="included_by", max_depth=2),
        root=root,
        compile_commands_dir=root / "build",
    )
    assert report.edges == ["include/lib/derived.hpp", "src/use.cpp"]
    other = build_includes(
        IncludesRequest(file="other/base.hpp", direction="included_by"),
        root=root,
        compile_commands_dir=root / "build",
    )
    assert other.edges == ["src/other.cpp"]


def test_without_a_compile_database_only_relative_includes_resolve(tmp_path: Path) -> None:
    root = _cdb_project(tmp_path)
    report = build_includes(
        IncludesRequest(file="include/lib/derived.hpp", direction="includes"), root=root
    )
    assert report.edges == ["lib/base.hpp", "vector"]
