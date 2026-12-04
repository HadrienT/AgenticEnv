"""`configs/codeintel.yaml` reaches the tools: clangd's bounds, the index wait, and the build
tree a tool uses when the caller names none."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from codeintel.client import ClangdOptions
from codeintel.errors import IndexUnavailableError
from codeintel.schemas import ReferencesReport
from codeintel_mcp.schemas import CodeintelConfig, McpServerConfig
from codeintel_mcp.server import build_server
from codeintel_mcp.tools import dispatch as dispatch_mod
from codeintel_mcp.tools import references as references_tool
from pydantic import ValidationError

_REPO = Path(__file__).resolve().parents[3]
_TUNING = CodeintelConfig.model_validate(
    {
        "clangd": {
            "jobs": 16,
            "background_index_priority": "low",
            "index_wait_s": 120,
            "begin_grace_s": 5,
        },
        "build": {"preferred_build_dirs": ["build-cuda", "build"]},
    }
)


@pytest.fixture(autouse=True)
def _server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_mod, "record_tool_invocation", lambda inv: None)
    config = McpServerConfig(name="codeintel", tools_allowlist=["code.references"])
    dispatch_mod.init(config, _TUNING)


def _with_cdb(root: Path, build_dir: str) -> Path:
    path = root / build_dir
    path.mkdir(parents=True)
    (path / "compile_commands.json").write_text("[]", encoding="utf-8")
    return path


def test_the_first_preferred_build_dir_with_a_compile_database_wins(tmp_path: Path) -> None:
    (tmp_path / "build-cuda").mkdir()  # exists, but never configured
    build = _with_cdb(tmp_path, "build")
    assert dispatch_mod.compile_commands_dir(str(tmp_path), None) == build
    cuda = tmp_path / "build-cuda"
    (cuda / "compile_commands.json").write_text("[]", encoding="utf-8")
    assert dispatch_mod.compile_commands_dir(str(tmp_path), None) == cuda


def test_an_explicit_build_dir_is_used_as_given(tmp_path: Path) -> None:
    _with_cdb(tmp_path, "build-cuda")
    assert dispatch_mod.compile_commands_dir(str(tmp_path), "build") == tmp_path / "build"
    assert dispatch_mod.compile_commands_dir(str(tmp_path), "/abs/b") == Path("/abs/b")


def test_no_compile_database_anywhere_is_an_index_error(tmp_path: Path) -> None:
    with pytest.raises(IndexUnavailableError, match="preferred build directories"):
        dispatch_mod.compile_commands_dir(str(tmp_path), None)


def test_clangd_options_follow_the_config() -> None:
    assert dispatch_mod.clangd_options() == ClangdOptions(
        jobs=16, background_index_priority="low", index_wait_s=120.0, begin_grace_s=5.0
    )


def test_references_tool_passes_the_resolved_dir_and_the_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cuda = _with_cdb(tmp_path, "build-cuda")
    seen: dict[str, Any] = {}

    def fake(request: Any, **kwargs: Any) -> ReferencesReport:
        seen.update(kwargs)
        return ReferencesReport(ok=True)

    monkeypatch.setattr(references_tool, "run_references", fake)
    references_tool.references(root=str(tmp_path), file="a.hpp", line=1, column=1)
    assert seen["compile_commands_dir"] == cuda
    assert seen["options"].jobs == 16


def test_build_dir_is_optional_in_the_tool_schemas() -> None:
    config = McpServerConfig(name="codeintel", tools_allowlist=["code.references"])
    tools = {t.name: t for t in asyncio.run(build_server(config, _TUNING).list_tools())}
    schema = tools["code.references"].input_schema
    assert "build_dir" in schema["properties"]
    assert "build_dir" not in schema.get("required", [])


def test_the_checked_in_config_is_valid_and_bounds_clangd() -> None:
    raw = yaml.safe_load((_REPO / "configs" / "codeintel.yaml").read_text(encoding="utf-8"))
    config = CodeintelConfig.model_validate(raw)
    assert config.clangd.jobs is not None and config.clangd.jobs <= 24
    assert config.build.preferred_build_dirs[0] == "build-cuda"
    assert config.registry_matrix.default_paths == ["src/pricers/registry.cpp"]


def test_registry_matrix_without_paths_scans_the_configured_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codeintel.schemas import RegistryMatrixReport
    from codeintel_mcp.tools import registry_matrix as registry_tool

    _with_cdb(tmp_path, "build-cuda")
    dispatch_mod.init(
        McpServerConfig(name="codeintel", tools_allowlist=["code.registry_matrix"]),
        _TUNING.model_copy(
            update={
                "registry_matrix": _TUNING.registry_matrix.model_copy(
                    update={"default_paths": ["src/pricers/registry.cpp"]}
                )
            }
        ),
    )
    seen: list[list[str]] = []

    def fake(request: Any, **kwargs: Any) -> RegistryMatrixReport:
        seen.append(request.paths)
        return RegistryMatrixReport(ok=True)

    monkeypatch.setattr(registry_tool, "run_registry_matrix", fake)
    registry_tool.registry_matrix(root=str(tmp_path))
    registry_tool.registry_matrix(root=str(tmp_path), paths=["src"])
    assert seen == [["src/pricers/registry.cpp"], ["src"]]


def test_a_misspelt_setting_fails_rather_than_leaving_clangd_unbounded() -> None:
    with pytest.raises(ValidationError):
        CodeintelConfig.model_validate({"clangd": {"job": 16}})
