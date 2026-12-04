from __future__ import annotations

from pathlib import Path

import pytest
from cppdev.errors import ProjectDiscoveryError
from cppdev.project import describe_project, list_presets, resolve_build_dir, select_build_dir


def test_list_presets_reads_configure_presets_json(cmake_project: Path) -> None:
    assert list_presets(cmake_project) == ["dev"]


def test_resolve_build_dir_substitutes_source_dir_macro(cmake_project: Path) -> None:
    build_dir = resolve_build_dir(cmake_project, "dev")

    assert build_dir == cmake_project / "build" / "dev"


def test_describe_project_reports_unconfigured_before_first_configure(
    cmake_project: Path,
) -> None:
    info = describe_project(cmake_project, preset="dev")

    assert info.presets == ["dev"]
    assert info.configured is False
    assert info.targets == []


_LAYOUT = (
    '{"version": 3, "configurePresets": ['
    '{"name": "default", "binaryDir": "${sourceDir}/build"},'
    '{"name": "debug", "inherits": "default"},'
    '{"name": "release", "inherits": ["base-flags", "default"]},'
    '{"name": "base-flags"},'
    '{"name": "per-preset", "binaryDir": "out/${presetName}"},'
    '{"name": "child", "inherits": "per-preset"},'
    '{"name": "cuda", "inherits": "default", "binaryDir": "${sourceDir}/build-cuda"}]}'
)


@pytest.fixture
def layout(tmp_path: Path) -> Path:
    (tmp_path / "CMakePresets.json").write_text(_LAYOUT, encoding="utf-8")
    return tmp_path


def test_binary_dir_is_inherited_from_the_parent_preset(layout: Path) -> None:
    assert resolve_build_dir(layout, "debug") == layout / "build"


def test_binary_dir_is_searched_through_inherits_in_order(layout: Path) -> None:
    assert resolve_build_dir(layout, "release") == layout / "build"


def test_preset_name_macro_names_the_preset_being_configured(layout: Path) -> None:
    assert resolve_build_dir(layout, "per-preset") == layout / "out" / "per-preset"
    assert resolve_build_dir(layout, "child") == layout / "out" / "child"


def test_an_inheritance_cycle_is_reported(tmp_path: Path) -> None:
    (tmp_path / "CMakePresets.json").write_text(
        '{"version": 3, "configurePresets": [{"name": "a", "inherits": "b"},'
        '{"name": "b", "inherits": "a"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ProjectDiscoveryError, match="cycle"):
        resolve_build_dir(tmp_path, "a")


def test_the_preferred_tree_is_chosen_when_it_exists(layout: Path) -> None:
    (layout / "build").mkdir()
    (layout / "build-cuda").mkdir()

    build_dir, preset = select_build_dir(layout, preferred_build_dirs=["build-cuda"])

    assert (build_dir, preset) == (layout / "build-cuda", "cuda")


def test_the_next_preferred_tree_is_used_when_the_first_is_missing(layout: Path) -> None:
    (layout / "build").mkdir()

    build_dir, preset = select_build_dir(layout, preferred_build_dirs=["build-cuda", "build"])

    assert build_dir == layout / "build"
    assert preset is None  # default, debug and release share build/: no guess


def test_no_preset_and_no_preferred_tree_asks_for_a_preset(layout: Path) -> None:
    with pytest.raises(ProjectDiscoveryError, match="pass a preset"):
        select_build_dir(layout, preferred_build_dirs=["build-cuda"])


def test_an_explicit_preset_wins_over_the_preferred_tree(layout: Path) -> None:
    (layout / "build-cuda").mkdir()

    build_dir, preset = select_build_dir(
        layout, preset="debug", preferred_build_dirs=["build-cuda"]
    )

    assert (build_dir, preset) == (layout / "build", "debug")


def test_a_relative_build_dir_is_relative_to_the_project_root(layout: Path) -> None:
    build_dir, preset = select_build_dir(layout, build_dir="build-cuda")

    assert (build_dir, preset) == (layout / "build-cuda", "cuda")


def test_describe_project_without_preset_reports_the_preferred_tree(layout: Path) -> None:
    (layout / "build-cuda").mkdir()

    info = describe_project(layout, preferred_build_dirs=["build-cuda"])

    assert info.build_dir == str(layout / "build-cuda")
    assert info.preset == "cuda"
    assert info.configured is False
