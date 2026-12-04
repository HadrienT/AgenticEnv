"""`cpp.targets` lists the project's targets under Ninja too (issue #102). Ninja's `help`
lists only the outputs nothing depends on, which leaves out every executable `all` builds."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from cppdev.project import describe_project, list_targets

_PROJECT_TARGETS = ["app", "core", "gen_tables", "objs", "plugin", "sub_tool"]

needs_cmake = pytest.mark.skipif(not shutil.which("cmake"), reason="needs cmake")


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One target of each kind: executable, static, shared and object libraries, a custom
    target, a target in a subdirectory, an interface library (not buildable), and CTest's
    dashboard targets."""
    root = tmp_path_factory.mktemp("targets")
    (root / "src").mkdir()
    (root / "sub").mkdir()
    for name in ("a", "b", "c", "d"):
        (root / "src" / f"{name}.cpp").write_text(f"int {name}() {{ return 1; }}\n")
    (root / "src" / "main.cpp").write_text("int main() { return 0; }\n")
    (root / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\n"
        "project(fixture LANGUAGES CXX)\n"
        "include(CTest)\n"
        "add_library(core STATIC src/a.cpp)\n"
        "add_library(plugin SHARED src/b.cpp)\n"
        "add_library(objs OBJECT src/c.cpp)\n"
        "add_library(headers INTERFACE)\n"
        "add_executable(app src/main.cpp)\n"
        "target_link_libraries(app core)\n"
        "add_custom_target(gen_tables COMMAND ${CMAKE_COMMAND} -E echo tables)\n"
        "add_subdirectory(sub)\n"
        "add_test(NAME app_runs COMMAND app)\n",
        encoding="utf-8",
    )
    (root / "sub" / "CMakeLists.txt").write_text(
        "add_executable(sub_tool ../src/main.cpp ../src/d.cpp)\n", encoding="utf-8"
    )
    return root


def _configure(root: Path, generator: str, build: str) -> Path:
    subprocess.run(  # noqa: S603
        ["cmake", "-S", str(root), "-B", str(root / build), "-G", generator,  # noqa: S607
         "-DCMAKE_BUILD_TYPE=Release"],
        check=True,
        capture_output=True,
    )  # fmt: skip
    return root / build


@needs_cmake
@pytest.mark.skipif(not shutil.which("ninja"), reason="needs ninja")
def test_ninja_lists_every_target_of_the_project(project: Path) -> None:
    build = _configure(project, "Ninja", "build-ninja")

    assert list_targets(build) == _PROJECT_TARGETS


@needs_cmake
def test_makefiles_list_the_same_targets_without_object_files(project: Path) -> None:
    build = _configure(project, "Unix Makefiles", "build-make")

    assert list_targets(build) == _PROJECT_TARGETS


@needs_cmake
@pytest.mark.skipif(not shutil.which("ninja"), reason="needs ninja")
def test_cpp_targets_on_a_configured_ninja_tree(project: Path) -> None:
    _configure(project, "Ninja", "build-cuda")

    info = describe_project(project, preferred_build_dirs=["build-cuda"])

    assert info.configured is True
    assert info.targets == _PROJECT_TARGETS
