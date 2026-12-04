from __future__ import annotations

import json
import shutil
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Protocol

from codeintel.errors import ClangdNotFoundError
from codeintel.lsp import LspClient
from codeintel.paths import to_uri
from codeintel.schemas import IndexReadiness

_DEFAULT_INITIALIZE_TIMEOUT_S = 30.0
# The `$/progress` token clangd reports its background index under.
_BACKGROUND_INDEX_TOKEN = "backgroundIndexProgress"


@dataclass(frozen=True)
class ClangdOptions:
    """How `clangd` is started and how long a tool waits for its index. The MCP layer builds
    it from `configs/codeintel.yaml`; this package never reads YAML.

    `jobs`: clangd's `-j`, which is also the background indexer's worker count. Unset, clangd
    takes every core, and each worker holds a translation unit's AST in memory.
    `index_wait_s`: how long a tool waits for clangd to load (and bring up to date) its
    on-disk index before answering; past it, the answer is flagged incomplete.
    `begin_grace_s`: how long to wait for clangd to start that work at all.
    """

    clangd_path: str = "clangd"
    jobs: int | None = None
    background_index_priority: Literal["background", "low", "normal"] | None = None
    index_wait_s: float = 120.0
    begin_grace_s: float = 5.0

    def command(self) -> list[str]:
        # --limit-references=0: clangd stops at 1000 references by default, and
        # `code.references` promises an exhaustive `total_found`.
        args = [self.clangd_path, "--background-index", "--limit-references=0"]
        if self.jobs is not None:
            args.append(f"-j={self.jobs}")
        if self.background_index_priority is not None:
            args.append(f"--background-index-priority={self.background_index_priority}")
        return args


class ClangdClient(Protocol):
    """Everything a `code.*` tool needs from clangd. Real production calls hit `clangd` over

    LSP (`RealClangdClient`); tests inject a fake implementing this same contract.
    """

    def open_file(self, path: Path, *, timeout_s: float) -> str:
        """Sends `textDocument/didOpen`; returns the file's `file://` URI."""
        ...

    def workspace_symbol(self, query: str, *, timeout_s: float) -> list[dict[str, Any]]: ...

    def document_symbol(self, uri: str, *, timeout_s: float) -> list[dict[str, Any]]: ...

    def definition(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]: ...

    def hover(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> dict[str, Any] | None: ...

    def references(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]: ...

    def implementation(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]: ...

    def prepare_call_hierarchy(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]: ...

    def incoming_calls(
        self, item: Mapping[str, Any], *, timeout_s: float
    ) -> list[dict[str, Any]]: ...

    def outgoing_calls(
        self, item: Mapping[str, Any], *, timeout_s: float
    ) -> list[dict[str, Any]]: ...

    def ast(self, uri: str, *, timeout_s: float) -> dict[str, Any] | None:
        """The `textDocument/ast` clangd extension, for the whole file."""
        ...

    def wait_for_index(self) -> IndexReadiness:
        """Blocks until clangd has loaded its on-disk index and re-indexed what changed.

        A fresh clangd answers `references`, `implementation`, `workspace/symbol` and the call
        hierarchy from whatever part of the index it has loaded so far: called too early, it
        returns a subset with no error. Every tool whose answer spans other files calls this
        first.
        """
        ...


class _IndexProgress:
    """Follows clangd's `backgroundIndexProgress` reports (`begin`, `report`, `end`)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self.began = False
        self.ended = False
        self.message: str | None = None

    def on_notification(self, method: str, params: Mapping[str, Any]) -> None:
        if method != "$/progress" or params.get("token") != _BACKGROUND_INDEX_TOKEN:
            return
        value = params.get("value")
        if not isinstance(value, Mapping):
            return
        with self._cond:
            kind = value.get("kind")
            if kind == "begin":
                self.began, self.ended = True, False
            elif kind == "end":
                self.ended = True
            message = value.get("message")
            if isinstance(message, str):
                self.message = message
            self._cond.notify_all()

    def wait_began(self, timeout_s: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self.began, timeout=timeout_s)

    def wait_ended(self, timeout_s: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self.ended, timeout=timeout_s)


class RealClangdClient:
    """Wraps `LspClient` with clangd's `initialize` handshake and per-tool LSP methods."""

    def __init__(
        self,
        lsp: LspClient,
        *,
        root: Path,
        progress: _IndexProgress | None = None,
        options: ClangdOptions | None = None,
    ) -> None:
        self._lsp = lsp
        self._root = root
        self._opened: set[str] = set()
        self._progress = progress if progress is not None else _IndexProgress()
        self._options = options if options is not None else ClangdOptions()
        self._compile_commands_dir: Path | None = None

    def initialize(self, *, compile_commands_dir: Path, timeout_s: float) -> None:
        self._compile_commands_dir = compile_commands_dir
        params: dict[str, Any] = {
            "processId": None,
            "rootUri": to_uri(self._root),
            "capabilities": {
                "offsetEncoding": ["utf-8", "utf-16"],
                # Without it, clangd reports no background-index progress (wait_for_index).
                "window": {"workDoneProgress": True},
                "textDocument": {
                    "references": {"container": True},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    # Markdown puts the declaration in a fenced block (hovertext.py).
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                },
            },
            "initializationOptions": {
                "compilationDatabasePath": str(compile_commands_dir),
            },
        }
        self._lsp.request("initialize", params, timeout_s=timeout_s)
        self._lsp.notify("initialized", {})

    def wait_for_index(self) -> IndexReadiness:
        started = time.perf_counter()
        if not self._opened:
            # clangd loads the compilation database, and starts its index, when the first
            # file opens; `workspace/symbol` alone would query an empty index.
            first = self._first_compiled_file()
            if first is not None:
                self.open_file(first, timeout_s=self._options.begin_grace_s)
        began = self._progress.wait_began(self._options.begin_grace_s)
        ended = began and self._progress.wait_ended(
            max(0.0, self._options.index_wait_s - (time.perf_counter() - started))
        )
        waited_ms = int((time.perf_counter() - started) * 1000)
        if ended:
            return IndexReadiness(complete=True, waited_ms=waited_ms)
        if not began:
            warning = (
                f"clangd reported no background-index activity within "
                f"{self._options.begin_grace_s:g}s; results spanning other files may be "
                "incomplete"
            )
        else:
            warning = (
                f"clangd's index was still loading or re-indexing after "
                f"{self._options.index_wait_s:g}s (at {self._progress.message or '?'}); "
                "results spanning other files may be incomplete, call again later"
            )
        return IndexReadiness(
            complete=False, waited_ms=waited_ms, progress=self._progress.message, warning=warning
        )

    def _first_compiled_file(self) -> Path | None:
        if self._compile_commands_dir is None:
            return None
        try:
            entries = json.loads(
                (self._compile_commands_dir / "compile_commands.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            return None
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get("file"), str):
                path = Path(entry["file"])
                if not path.is_absolute() and isinstance(entry.get("directory"), str):
                    path = Path(entry["directory"]) / path
                if path.is_file():
                    return path
        return None

    def shutdown(self, *, timeout_s: float) -> None:
        self._lsp.request("shutdown", {}, timeout_s=timeout_s)
        self._lsp.notify("exit", {})

    def open_file(self, path: Path, *, timeout_s: float) -> str:
        uri = to_uri(path)
        if uri not in self._opened:
            text = path.read_text(encoding="utf-8")
            self._lsp.notify(
                "textDocument/didOpen",
                {"textDocument": {"uri": uri, "languageId": "cpp", "version": 1, "text": text}},
            )
            self._opened.add(uri)
        return uri

    def workspace_symbol(self, query: str, *, timeout_s: float) -> list[dict[str, Any]]:
        result = self._lsp.request("workspace/symbol", {"query": query}, timeout_s=timeout_s)
        return list(result) if result else []

    def document_symbol(self, uri: str, *, timeout_s: float) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "textDocument/documentSymbol", {"textDocument": {"uri": uri}}, timeout_s=timeout_s
        )
        return list(result) if result else []

    def definition(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "textDocument/definition",
            {"textDocument": {"uri": uri}, "position": {"line": line, "character": column}},
            timeout_s=timeout_s,
        )
        return _as_list(result)

    def hover(self, uri: str, line: int, column: int, *, timeout_s: float) -> dict[str, Any] | None:
        result = self._lsp.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": {"line": line, "character": column}},
            timeout_s=timeout_s,
        )
        return dict(result) if result else None

    def references(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "textDocument/references",
            {
                "textDocument": {"uri": uri},
                "position": {"line": line, "character": column},
                "context": {"includeDeclaration": False},
            },
            timeout_s=timeout_s,
        )
        return list(result) if result else []

    def implementation(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "textDocument/implementation",
            {"textDocument": {"uri": uri}, "position": {"line": line, "character": column}},
            timeout_s=timeout_s,
        )
        return _as_list(result)

    def prepare_call_hierarchy(
        self, uri: str, line: int, column: int, *, timeout_s: float
    ) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "textDocument/prepareCallHierarchy",
            {"textDocument": {"uri": uri}, "position": {"line": line, "character": column}},
            timeout_s=timeout_s,
        )
        return list(result) if result else []

    def incoming_calls(self, item: Mapping[str, Any], *, timeout_s: float) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "callHierarchy/incomingCalls", {"item": item}, timeout_s=timeout_s
        )
        return list(result) if result else []

    def outgoing_calls(self, item: Mapping[str, Any], *, timeout_s: float) -> list[dict[str, Any]]:
        result = self._lsp.request(
            "callHierarchy/outgoingCalls", {"item": item}, timeout_s=timeout_s
        )
        return list(result) if result else []

    def ast(self, uri: str, *, timeout_s: float) -> dict[str, Any] | None:
        # No `range`: clangd then returns the whole translation unit, and it rejects
        # a range past the end of the file.
        result = self._lsp.request(
            "textDocument/ast", {"textDocument": {"uri": uri}}, timeout_s=timeout_s
        )
        return dict(result) if isinstance(result, dict) else None


def _as_list(result: Any) -> list[dict[str, Any]]:
    """`textDocument/definition`/`implementation` may return one `Location` or a list."""
    if result is None:
        return []
    if isinstance(result, list):
        return list(result)
    return [result]


class ClangdSession:
    """Owns one `clangd` subprocess for the lifetime of a single tool call.

    The on-disk background index (`.cache/clangd/index/` next to `compile_commands.json`) is
    what makes this cheap across calls (I1/I2): clangd re-reads cached `*.idx` shards instead
    of reparsing the whole project every time.
    """

    def __init__(
        self,
        root: Path,
        compile_commands_dir: Path,
        *,
        options: ClangdOptions | None = None,
        extra_args: Sequence[str] = (),
    ) -> None:
        options = options if options is not None else ClangdOptions()
        if shutil.which(options.clangd_path) is None:
            raise ClangdNotFoundError(
                f"clangd not found on PATH: {options.clangd_path}",
                details={"binary": options.clangd_path},
            )
        self._root = root
        self._compile_commands_dir = compile_commands_dir
        progress = _IndexProgress()
        self._lsp = LspClient(
            [*options.command(), *extra_args], cwd=root, on_notification=progress.on_notification
        )
        self._client = RealClangdClient(self._lsp, root=root, progress=progress, options=options)

    def __enter__(self) -> ClangdClient:
        self._lsp.start()
        self._client.initialize(
            compile_commands_dir=self._compile_commands_dir,
            timeout_s=_DEFAULT_INITIALIZE_TIMEOUT_S,
        )
        return self._client

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            self._client.shutdown(timeout_s=5.0)
        except Exception:  # noqa: BLE001 - best-effort cleanup, never mask the real error
            pass
        finally:
            self._lsp.stop()
