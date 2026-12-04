"""Tools whose answer spans other files wait for clangd's index and say if it was incomplete;
tools that answer from the file they open do not wait."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from codeintel.callgraph import call_graph
from codeintel.definition import definition
from codeintel.diff_context import diff_context
from codeintel.find_symbol import find_symbol
from codeintel.implementations import implementations
from codeintel.outline import outline
from codeintel.references import references
from codeintel.registry_matrix import registry_matrix
from codeintel.schemas import (
    CallGraphRequest,
    DefinitionRequest,
    DiffContextRequest,
    FindSymbolRequest,
    ImplementationsRequest,
    IndexReadiness,
    OutlineRequest,
    ReferencesRequest,
    RegistryMatrixRequest,
    SignatureRequest,
)
from codeintel.signature import signature

_INCOMPLETE = IndexReadiness(
    complete=False, waited_ms=120_000, progress="12/336", warning="still loading (12/336)"
)


def _common(project: Path, client: Any) -> dict[str, Any]:
    return {
        "root": project,
        "compile_commands_dir": project / "build",
        "timeout_s": 5.0,
        "client": client,
    }


_INDEX_DEPENDENT: dict[str, Callable[[Path, Any], Any]] = {
    "find_symbol": lambda p, c: find_symbol(FindSymbolRequest(query="foo"), **_common(p, c)),
    "references": lambda p, c: references(
        ReferencesRequest(file="src/foo.cpp", line=1, column=5), **_common(p, c)
    ),
    "implementations": lambda p, c: implementations(
        ImplementationsRequest(file="src/foo.cpp", line=1, column=5), **_common(p, c)
    ),
    "definition": lambda p, c: definition(
        DefinitionRequest(file="src/foo.cpp", line=1, column=5), **_common(p, c)
    ),
    "callers": lambda p, c: call_graph(
        CallGraphRequest(file="src/foo.cpp", line=1, column=5, direction="callers"),
        **_common(p, c),
    ),
}

_FILE_LOCAL: dict[str, Callable[[Path, Any], Any]] = {
    "outline": lambda p, c: outline(OutlineRequest(file="src/foo.cpp"), **_common(p, c)),
    "signature": lambda p, c: signature(
        SignatureRequest(file="src/foo.cpp", line=1, column=5), **_common(p, c)
    ),
    "registry_matrix": lambda p, c: registry_matrix(
        RegistryMatrixRequest(paths=["src"]),
        function_names=["register_pricer"],
        key_enums={},
        **_common(p, c),
    ),
}


@pytest.mark.parametrize("tool", sorted(_INDEX_DEPENDENT))
def test_index_dependent_tools_report_an_incomplete_index(
    tool: str, cpp_project: Path, fake_client: Any
) -> None:
    fake_client.readiness = _INCOMPLETE
    report = _INDEX_DEPENDENT[tool](cpp_project, fake_client)
    assert fake_client.index_waits == 1
    assert report.index.complete is False
    assert report.index.progress == "12/336"
    assert report.index.warning is not None and "12/336" in report.index.warning


@pytest.mark.parametrize("tool", sorted(_INDEX_DEPENDENT))
def test_index_dependent_tools_report_a_complete_index(
    tool: str, cpp_project: Path, fake_client: Any
) -> None:
    report = _INDEX_DEPENDENT[tool](cpp_project, fake_client)
    assert report.index.complete is True
    assert report.index.warning is None


@pytest.mark.parametrize("tool", sorted(_FILE_LOCAL))
def test_file_local_tools_do_not_wait(tool: str, cpp_project: Path, fake_client: Any) -> None:
    fake_client.readiness = _INCOMPLETE
    report = _FILE_LOCAL[tool](cpp_project, fake_client)
    assert fake_client.index_waits == 0
    assert report.index.complete is None


def test_diff_context_waits_before_counting_references(
    cpp_project: Path, fake_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "codeintel.diff_context._changed_ranges", lambda *a, **k: {"src/foo.cpp": [(1, 1)]}
    )
    fake_client.readiness = _INCOMPLETE
    report = diff_context(DiffContextRequest(base_ref="main"), **_common(cpp_project, fake_client))
    assert fake_client.index_waits == 1
    assert report.index.complete is False


def test_a_stale_compile_database_warning_is_kept_next_to_the_index_one(
    cpp_project: Path, fake_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codeintel.schemas import IndexInfo

    monkeypatch.setattr(
        "codeintel.references.check_index_status",
        lambda *a: IndexInfo(stale=True, warning="compile_commands.json changed"),
    )
    fake_client.readiness = _INCOMPLETE
    report = _INDEX_DEPENDENT["references"](cpp_project, fake_client)
    assert report.index.stale is True
    assert report.index.warning == "compile_commands.json changed; still loading (12/336)"
