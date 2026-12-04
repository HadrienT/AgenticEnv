from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from codeintel.paths import cap_list, to_relative, walk_sources
from codeintel.schemas import IncludesReport, IncludesRequest

# `#include` directives only: unlike code.registry_matrix, no semantic extraction is claimed
# here, so a regex over the directive syntax itself is legitimate (WP03 §10 forbids regex only
# for *registry* extraction, where dispatch is indirect and dynamic).
_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*([<"])([^">]+)[">]')

_SOURCE_SUFFIXES = {".cpp", ".cc", ".cxx", ".cu", ".hpp", ".hh", ".hxx", ".h", ".ipp", ".cuh"}


@dataclass(frozen=True)
class SearchPath:
    """Where the compiler looks for an `#include`, from `compile_commands.json`.

    `"x"` is looked up next to the including file, then in `-iquote`, `-I` and `-isystem`
    directories; `<x>` in `-I` and `-isystem` only. The directories are the union over every
    translation unit (a header has no compile command of its own).
    """

    quote_dirs: tuple[Path, ...] = ()
    include_dirs: tuple[Path, ...] = ()
    system_dirs: tuple[Path, ...] = ()

    @classmethod
    def from_compile_commands(cls, compile_commands_dir: Path | None) -> SearchPath:
        if compile_commands_dir is None:
            return cls()
        try:
            entries = json.loads(
                (compile_commands_dir / "compile_commands.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            return cls()
        dirs: dict[str, dict[Path, None]] = {"-iquote": {}, "-I": {}, "-isystem": {}}
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            directory = Path(str(entry.get("directory", ".")))
            for flag, value in _include_flags(_arguments(entry)):
                path = Path(value)
                dirs[flag][(path if path.is_absolute() else directory / path).resolve()] = None
        return cls(
            quote_dirs=tuple(dirs["-iquote"]),
            include_dirs=tuple(dirs["-I"]),
            system_dirs=tuple(dirs["-isystem"]),
        )

    def resolve(self, from_file: Path, target: str, *, quoted: bool) -> Path | None:
        candidates: list[Path] = []
        if quoted:
            candidates.append(from_file.parent)
            candidates.extend(self.quote_dirs)
        candidates.extend(self.include_dirs)
        candidates.extend(self.system_dirs)
        for directory in candidates:
            path = directory / target
            if path.is_file():
                return path.resolve()
        return None


def _arguments(entry: dict[str, object]) -> list[str]:
    arguments = entry.get("arguments")
    if isinstance(arguments, list):
        return [str(a) for a in arguments]
    command = entry.get("command")
    return shlex.split(command) if isinstance(command, str) else []


def _include_flags(arguments: list[str]) -> Iterator[tuple[str, str]]:
    """(`-I` | `-isystem` | `-iquote`, directory) pairs, joined (`-Idir`) or separate."""
    i = 0
    while i < len(arguments):
        arg = arguments[i]
        for flag in ("-isystem", "-iquote", "-I"):
            if arg == flag and i + 1 < len(arguments):
                yield flag, arguments[i + 1]
                i += 1
                break
            if arg.startswith(flag) and len(arg) > len(flag):
                yield flag, arg[len(flag) :]
                break
        i += 1


@dataclass
class _Graph:
    root: Path
    search: SearchPath
    _direct: dict[Path, list[tuple[str, Path | None]]] = field(default_factory=dict)

    def direct(self, file_path: Path) -> list[tuple[str, Path | None]]:
        """Each `#include` of `file_path` as written, with the file it resolves to, if any."""
        cached = self._direct.get(file_path)
        if cached is not None:
            return cached
        edges: list[tuple[str, Path | None]] = []
        if file_path.is_file():
            text = file_path.read_text(encoding="utf-8", errors="replace")
            for line in text.splitlines():
                match = _INCLUDE_RE.match(line)
                if match:
                    quoted, target = match.group(1) == '"', match.group(2)
                    edges.append((target, self.search.resolve(file_path, target, quoted=quoted)))
        self._direct[file_path] = edges
        return edges

    def reverse(self) -> dict[Path, list[Path]]:
        """Includer lists for every project file, built in one pass over the tree."""
        includers: dict[Path, list[Path]] = {}
        for candidate in _project_files(self.root):
            for _, resolved in self.direct(candidate):
                if resolved is not None:
                    includers.setdefault(resolved, []).append(candidate)
        return includers


def _project_files(root: Path) -> list[Path]:
    return [p.resolve() for p in walk_sources(root, _SOURCE_SUFFIXES)]


def build_includes(
    request: IncludesRequest, *, root: Path, compile_commands_dir: Path | None = None
) -> IncludesReport:
    """Static `#include` graph, one direction, bounded depth (clangd has no such LSP method).

    Includes resolve as the compiler resolves them (`SearchPath`); an include that resolves
    to nothing (a standard header with no `-isystem` for it) is listed as written. Without a
    compilation database, only paths relative to the including file resolve.
    """
    graph = _Graph(
        root=root.resolve(), search=SearchPath.from_compile_commands(compile_commands_dir)
    )
    if request.direction == "includes":
        edges = _bfs_includes(graph, request.file, request.max_depth)
    else:
        edges = _bfs_included_by(graph, request.file, request.max_depth)
    kept, truncated = cap_list(edges, request.max_results)
    return IncludesReport(
        ok=True, file=request.file, direction=request.direction, edges=kept, truncated=truncated
    )


def _bfs_includes(graph: _Graph, file: str, max_depth: int) -> list[str]:
    start = (graph.root / file).resolve()
    visited = {start}
    frontier = [start]
    edges: list[str] = []
    for _ in range(max(1, max_depth)):
        next_frontier: list[Path] = []
        for current in frontier:
            for target, resolved in graph.direct(current):
                edges.append(target if resolved is None else to_relative(resolved, graph.root))
                if resolved is not None and resolved not in visited:
                    visited.add(resolved)
                    next_frontier.append(resolved)
        frontier = next_frontier
        if not frontier:
            break
    return edges


def _bfs_included_by(graph: _Graph, file: str, max_depth: int) -> list[str]:
    start = (graph.root / file).resolve()
    includers = graph.reverse()
    visited = {start}
    frontier = [start]
    edges: list[str] = []
    for _ in range(max(1, max_depth)):
        next_frontier: list[Path] = []
        for current in frontier:
            for includer in includers.get(current, []):
                edges.append(to_relative(includer, graph.root))
                if includer not in visited:
                    visited.add(includer)
                    next_frontier.append(includer)
        frontier = next_frontier
        if not frontier:
            break
    return edges
