from __future__ import annotations

import sys
from pathlib import Path

import pytest
from codeintel.client import (
    ClangdOptions,
    ClangdSession,
    RealClangdClient,
    _as_list,
    _IndexProgress,
)
from codeintel.errors import ClangdNotFoundError
from codeintel.lsp import LspClient

_FIXTURE = Path(__file__).parent / "fixtures" / "fake_lsp_server.py"


def _connected_client(tmp_path: Path) -> RealClangdClient:
    lsp = LspClient([sys.executable, str(_FIXTURE)], cwd=tmp_path)
    lsp.start()
    return RealClangdClient(lsp, root=tmp_path)


def test_open_file_sends_did_open_once(tmp_path: Path) -> None:
    file_path = tmp_path / "foo.cpp"
    file_path.write_text("int foo() { return 1; }\n", encoding="utf-8")
    client = _connected_client(tmp_path)
    try:
        uri1 = client.open_file(file_path, timeout_s=5.0)
        uri2 = client.open_file(file_path, timeout_s=5.0)
        assert uri1 == uri2
        assert uri1 == file_path.resolve().as_uri()
    finally:
        client._lsp.stop()


def test_hover_request_shape(tmp_path: Path) -> None:
    client = _connected_client(tmp_path)
    try:
        result = client.hover("file:///x.cpp", 3, 4, timeout_s=5.0)
        assert result == {
            "echo": {
                "textDocument": {"uri": "file:///x.cpp"},
                "position": {"line": 3, "character": 4},
            }
        }
    finally:
        client._lsp.stop()


def test_as_list_normalizes_single_and_list_and_none() -> None:
    assert _as_list(None) == []
    assert _as_list({"a": 1}) == [{"a": 1}]
    assert _as_list([{"a": 1}, {"b": 2}]) == [{"a": 1}, {"b": 2}]


def test_clangd_session_raises_when_binary_missing(tmp_path: Path) -> None:
    with pytest.raises(ClangdNotFoundError):
        ClangdSession(
            tmp_path,
            tmp_path / "build",
            options=ClangdOptions(clangd_path="definitely-not-clangd-xyz"),
        )


def _progress(progress: _IndexProgress, kind: str, message: str | None = None) -> None:
    value: dict[str, object] = {"kind": kind}
    if message is not None:
        value["message"] = message
    progress.on_notification("$/progress", {"token": "backgroundIndexProgress", "value": value})


def _waiting_client(tmp_path: Path, progress: _IndexProgress, **options: float) -> RealClangdClient:
    # Never initialized: no compile database, so wait_for_index opens nothing.
    lsp = LspClient([sys.executable, str(_FIXTURE)], cwd=tmp_path)
    return RealClangdClient(lsp, root=tmp_path, progress=progress, options=ClangdOptions(**options))


def test_wait_for_index_is_complete_once_clangd_reports_the_end(tmp_path: Path) -> None:
    progress = _IndexProgress()
    _progress(progress, "begin")
    _progress(progress, "report", "335/336")
    _progress(progress, "end")
    readiness = _waiting_client(tmp_path, progress).wait_for_index()
    assert readiness.complete is True
    assert readiness.warning is None


def test_wait_for_index_flags_an_index_still_loading(tmp_path: Path) -> None:
    progress = _IndexProgress()
    _progress(progress, "begin")
    _progress(progress, "report", "12/336")
    readiness = _waiting_client(
        tmp_path, progress, index_wait_s=0.2, begin_grace_s=0.1
    ).wait_for_index()
    assert readiness.complete is False
    assert readiness.progress == "12/336"
    assert readiness.warning is not None and "12/336" in readiness.warning


def test_wait_for_index_flags_a_clangd_that_never_started_indexing(tmp_path: Path) -> None:
    readiness = _waiting_client(
        tmp_path, _IndexProgress(), index_wait_s=0.2, begin_grace_s=0.1
    ).wait_for_index()
    assert readiness.complete is False
    assert readiness.warning is not None and "no background-index activity" in readiness.warning


def test_wait_for_index_wakes_up_when_the_end_arrives_later(tmp_path: Path) -> None:
    import threading

    progress = _IndexProgress()
    _progress(progress, "begin")
    threading.Timer(0.2, lambda: _progress(progress, "end")).start()
    readiness = _waiting_client(tmp_path, progress, index_wait_s=5.0).wait_for_index()
    assert readiness.complete is True
    assert 100 <= readiness.waited_ms < 5000


def test_index_progress_ignores_other_tokens_and_methods() -> None:
    progress = _IndexProgress()
    progress.on_notification("$/progress", {"token": "other", "value": {"kind": "end"}})
    progress.on_notification("window/logMessage", {"message": "x"})
    assert not progress.began and not progress.ended


def test_a_new_begin_after_an_end_means_more_work() -> None:
    progress = _IndexProgress()
    _progress(progress, "begin")
    _progress(progress, "end")
    _progress(progress, "begin")
    assert progress.began and not progress.ended


def test_clangd_command_bounds_workers_and_lifts_the_reference_limit() -> None:
    command = ClangdOptions(jobs=16, background_index_priority="low").command()
    assert command[:2] == ["clangd", "--background-index"]
    assert "-j=16" in command
    assert "--background-index-priority=low" in command
    assert "--limit-references=0" in command
    assert not any(a.startswith("-j") for a in ClangdOptions().command())


def test_first_compiled_file_resolves_relative_entries(tmp_path: Path) -> None:
    import json

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cpp").write_text("int a;\n", encoding="utf-8")
    build = tmp_path / "build"
    build.mkdir()
    (build / "compile_commands.json").write_text(
        json.dumps(
            [
                {"directory": str(tmp_path), "file": "src/missing.cpp", "command": "c++"},
                {"directory": str(tmp_path), "file": "src/a.cpp", "command": "c++"},
            ]
        ),
        encoding="utf-8",
    )
    client = _waiting_client(tmp_path, _IndexProgress())
    client._compile_commands_dir = build
    assert client._first_compiled_file() == tmp_path / "src" / "a.cpp"
