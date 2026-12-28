from __future__ import annotations

import os
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest
from qmharness.driver import (
    build_fingerprint,
    extension_suffix,
    find_module_file,
    newest_source_mtime,
)
from qmharness.errors import ModuleFingerprintError

_MODULE_NAME = f"quantmodeling{EXTENSION_SUFFIXES[0]}"


def _write_cmake_cache(build_dir: Path) -> None:
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "CMakeCache.txt").write_text(
        "CMAKE_CXX_COMPILER:FILEPATH=/usr/bin/c++\n"
        "CMAKE_BUILD_TYPE:STRING=Release\n"
        "# a comment line, ignored\n",
        encoding="utf-8",
    )


def test_build_fingerprint_reads_cache_and_hashes_module(tmp_path: Path) -> None:
    root = tmp_path
    build_dir = tmp_path / "build"
    _write_cmake_cache(build_dir)
    module_dir = build_dir / "bindings" / "python"
    module_dir.mkdir(parents=True)
    module_file = module_dir / _MODULE_NAME
    module_file.write_bytes(b"fake shared object contents")

    def fake_run(args: list[str], cwd: Path) -> str:
        if args[:2] == ["git", "rev-parse"]:
            return "abc1234"
        if args[0] == "/usr/bin/c++":
            return "c++ (GCC) 13.2.0"
        raise AssertionError(f"unexpected command {args}")

    fingerprint = build_fingerprint(root, build_dir, "release", run=fake_run)
    assert fingerprint.commit == "abc1234"
    assert fingerprint.build_preset == "release"
    assert fingerprint.compiler == "/usr/bin/c++"
    assert fingerprint.optimization == "Release"
    assert fingerprint.module_path == str(module_file)
    assert len(fingerprint.module_sha256) == 64


def test_build_fingerprint_raises_without_cmake_cache(tmp_path: Path) -> None:
    with pytest.raises(ModuleFingerprintError):
        build_fingerprint(tmp_path, tmp_path / "build", "release", run=lambda a, c: "")


def test_build_fingerprint_reads_the_cache_of_the_module_s_own_build_tree(tmp_path: Path) -> None:
    # quant-modeling: `build/` is the C++ preset's tree, `build/pypkg` the editable install's.
    build_dir = tmp_path / "build"
    _write_cmake_cache(build_dir / "pypkg")
    (build_dir / "CMakeCache.txt").write_text(
        "CMAKE_CXX_COMPILER:FILEPATH=/usr/bin/other\nCMAKE_BUILD_TYPE:STRING=Debug\n",
        encoding="utf-8",
    )
    module_file = build_dir / "pypkg" / "install" / "platlib" / _MODULE_NAME
    module_file.parent.mkdir(parents=True)
    module_file.write_bytes(b"")

    def fingerprint() -> tuple[str, str]:
        found = build_fingerprint(tmp_path, build_dir, "default", run=lambda a, c: "x")
        return found.compiler, found.optimization

    assert fingerprint() == ("/usr/bin/c++", "Release")
    # A machine where only scripts/dev_install.sh ran has no cache in `build/` itself.
    (build_dir / "CMakeCache.txt").unlink()
    assert fingerprint() == ("/usr/bin/c++", "Release")


def test_build_fingerprint_raises_without_module_file(tmp_path: Path) -> None:
    build_dir = tmp_path / "build"
    _write_cmake_cache(build_dir)
    with pytest.raises(ModuleFingerprintError):
        build_fingerprint(
            tmp_path, build_dir, "release", run=lambda a, c: "abc1234" if "rev-parse" in a else ""
        )


def test_find_module_file_needs_a_module_for_this_python(tmp_path: Path) -> None:
    (tmp_path / "quantmodeling.cpython-39-x86_64-linux-gnu.so").write_bytes(b"")

    with pytest.raises(ModuleFingerprintError):
        find_module_file(tmp_path)


def test_find_module_file_takes_the_newest_build_for_the_suffix(tmp_path: Path) -> None:
    old = tmp_path / "a" / "quantmodeling.cpython-313-x86_64-linux-gnu.so"
    new = tmp_path / "b" / "quantmodeling.cpython-313-x86_64-linux-gnu.so"
    other = tmp_path / "c" / "quantmodeling.cpython-312-x86_64-linux-gnu.so"
    for path, mtime in ((old, 1_000.0), (new, 2_000.0), (other, 3_000.0)):
        path.parent.mkdir()
        path.write_bytes(b"")
        os.utime(path, (mtime, mtime))

    assert find_module_file(tmp_path, ".cpython-313-x86_64-linux-gnu.so") == new


def test_extension_suffix_asks_the_other_interpreter(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(args: list[str], cwd: Path) -> str:
        calls.append(args)
        return ".cpython-313-x86_64-linux-gnu.so"

    suffix = extension_suffix(tmp_path / "python3.13", run=run)

    assert suffix == ".cpython-313-x86_64-linux-gnu.so"
    assert calls[0][:2] == [str(tmp_path / "python3.13"), "-I"]


def test_newest_source_mtime_only_looks_at_cpp_sources(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cpp").write_text("")
    (tmp_path / "src" / "notes.md").write_text("")
    os.utime(tmp_path / "src" / "a.cpp", (5.0, 5.0))
    os.utime(tmp_path / "src" / "notes.md", (9.0, 9.0))

    assert newest_source_mtime(tmp_path, ["src", "missing"]) == 5.0
