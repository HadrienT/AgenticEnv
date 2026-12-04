from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path

from cppdev.errors import ProjectDiscoveryError, ToolRunError
from cppdev.runner import run_command
from cppdev.schemas import ProjectInfo

_VAR_RE = re.compile(r"\$\{(?P<what>sourceDir|sourceParentDir|presetName)\}")
_PRESET_FILES = ("CMakePresets.json", "CMakeUserPresets.json")


def _read_presets_file(root: Path, name: str) -> dict[str, object]:
    path = root / name
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ProjectDiscoveryError(f"invalid JSON in {name}", details={"file": name}) from exc
    if not isinstance(data, dict):
        raise ProjectDiscoveryError(f"{name} must contain a JSON object", details={"file": name})
    return data


def _configure_presets(root: Path) -> dict[str, dict[str, object]]:
    """Every `configurePreset` by name, `CMakeUserPresets.json` after `CMakePresets.json`."""
    presets: dict[str, dict[str, object]] = {}
    for filename in _PRESET_FILES:
        entries = _read_presets_file(root, filename).get("configurePresets", [])
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                presets[entry["name"]] = entry
    return presets


def list_presets(root: Path) -> list[str]:
    """Names of every `configurePreset` from `CMakePresets.json` + `CMakeUserPresets.json`."""
    return list(_configure_presets(root))


def _resolve_binary_dir(binary_dir: str, root: Path, preset: str) -> Path:
    def substitute(match: re.Match[str]) -> str:
        what = match.group("what")
        if what == "sourceDir":
            return str(root)
        if what == "sourceParentDir":
            return str(root.parent)
        return preset

    resolved = _VAR_RE.sub(substitute, binary_dir)
    if "$" in resolved:
        raise ProjectDiscoveryError(
            "unsupported CMakePresets.json macro in binaryDir; configure the preset "
            "explicitly first",
            details={"binaryDir": binary_dir},
        )
    path = Path(resolved)
    # CMake resolves a relative binaryDir against the source directory.
    return path if path.is_absolute() else root / path


def _inherited_binary_dir(
    presets: dict[str, dict[str, object]], name: str, seen: tuple[str, ...] = ()
) -> str | None:
    """`binaryDir` of `name`, else of the first preset it inherits from that has one
    (CMake's rule: `inherits` is searched in order, depth first)."""
    if name in seen:
        raise ProjectDiscoveryError(
            f"preset inheritance cycle through {name!r}", details={"presets": [*seen, name]}
        )
    entry = presets.get(name)
    if entry is None:
        raise ProjectDiscoveryError(f"unknown preset: {name}", details={"preset": name})
    binary_dir = entry.get("binaryDir")
    if isinstance(binary_dir, str):
        return binary_dir
    parents = entry.get("inherits", [])
    if isinstance(parents, str):
        parents = [parents]
    if not isinstance(parents, list):
        return None
    for parent in parents:
        if isinstance(parent, str):
            found = _inherited_binary_dir(presets, parent, (*seen, name))
            if found is not None:
                return found
    return None


def resolve_build_dir(root: Path, preset: str) -> Path:
    """Best-effort resolution of a preset's `binaryDir`, following `inherits` and supporting
    the `${sourceDir}`, `${sourceParentDir}` and `${presetName}` macros."""
    presets = _configure_presets(root)
    if preset not in presets:
        raise ProjectDiscoveryError(f"unknown preset: {preset}", details={"preset": preset})
    binary_dir = _inherited_binary_dir(presets, preset)
    if binary_dir is None:
        raise ProjectDiscoveryError(
            f"preset {preset!r} has no binaryDir", details={"preset": preset}
        )
    # `${presetName}` is the preset being configured, even when binaryDir is inherited.
    return _resolve_binary_dir(binary_dir, root, preset)


def preset_for_build_dir(root: Path, build_dir: Path) -> str | None:
    """The one preset whose `binaryDir` is `build_dir`, `None` if none or several are.

    Several presets often share a tree (quant-modeling's `default`, `debug` and `release`
    all build into `build/`): naming one of them would be a guess.
    """
    target = build_dir.resolve()
    matches: list[str] = []
    for name in _configure_presets(root):
        try:
            if resolve_build_dir(root, name).resolve() == target:
                matches.append(name)
        except ProjectDiscoveryError:
            continue
    return matches[0] if len(matches) == 1 else None


def select_build_dir(
    root: Path,
    *,
    preset: str | None = None,
    build_dir: str | None = None,
    preferred_build_dirs: Sequence[str] = (),
) -> tuple[Path, str | None]:
    """Which build tree a tool works on, and the preset it belongs to (if one is known).

    In order: an explicit `build_dir` (relative to `root`), then the preset's `binaryDir`,
    then the first of `preferred_build_dirs` that exists under `root`, as quant-modeling's
    `scripts/test_affected.py` picks `build-cuda/` when it exists.
    """
    if build_dir is not None:
        path = Path(build_dir)
        path = path if path.is_absolute() else root / path
        return path, preset if preset is not None else preset_for_build_dir(root, path)
    if preset is not None:
        return resolve_build_dir(root, preset), preset
    for candidate in preferred_build_dirs:
        path = root / candidate
        if path.is_dir():
            return path, preset_for_build_dir(root, path)
    raise ProjectDiscoveryError(
        "no preset or build_dir given, and none of the preferred build directories exists; "
        "pass a preset",
        details={
            "preferred_build_dirs": list(preferred_build_dirs),
            "presets": list_presets(root),
        },
    )


def require_configured(build_dir: Path, *, preset: str | None) -> None:
    """Fails with a message the caller can act on, rather than a cmake/ctest error."""
    if not (build_dir / "CMakeCache.txt").is_file():
        hint = f"run cpp.configure with preset {preset!r}" if preset else "configure it first"
        raise ProjectDiscoveryError(
            f"build tree {build_dir} is not configured: {hint}",
            details={"build_dir": str(build_dir), "preset": preset},
        )


def read_cmake_cache(build_dir: Path) -> dict[str, str]:
    """`CMakeCache.txt`'s entries, `NAME:TYPE=value` -> {NAME: value}; empty if none."""
    cache = build_dir / "CMakeCache.txt"
    if not cache.is_file():
        return {}
    entries: dict[str, str] = {}
    for line in cache.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line or line.startswith(("#", "//")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        entries[key.split(":", 1)[0]] = value
    return entries


# Targets every CMake tree has, and CTest's dashboard targets (`include(CTest)`): not the
# project's own, never what a caller wants to build.
_BUILTIN_TARGETS = frozenset(
    {
        "all", "clean", "depend", "help", "test", "edit_cache", "rebuild_cache",
        "install", "install/local", "install/strip", "list_install_components",
        "package", "package_source",
    }
)  # fmt: skip
_DASHBOARD_RE = re.compile(
    r"^(?:Experimental|Nightly|Continuous)"
    r"(?:Start|Update|Configure|Build|Test|Coverage|MemCheck|MemoryCheck|Submit)?$"
)
# Makefile generators list each object file too: `... src/main.cpp.o`, `.i`, `.s`.
_OBJECT_SUFFIXES = (".o", ".obj", ".i", ".s")

# Ninja: CMake writes one link rule per target, `<LANG>_<KIND>_LINKER__<target>_<config>`,
# and one `cmake_object_order_depends_target_<target>` phony per target that compiles
# sources; a custom target is a phony `<target>` built from `CMakeFiles/<target>`.
_NINJA_LINKER_RE = re.compile(
    r"^\w+?_(?:EXECUTABLE|STATIC_LIBRARY|SHARED_LIBRARY|MODULE_LIBRARY)_LINKER__"
    r"(?P<name>.+)_(?P<config>[^_]*)$"
)
_NINJA_OBJECT_ORDER = "cmake_object_order_depends_target_"
_NINJA_CUSTOM_RE = re.compile(r"(?:^|/)CMakeFiles/(?P<name>[^/]+)$")


def _is_project_target(name: str) -> bool:
    return (
        name not in _BUILTIN_TARGETS
        and _DASHBOARD_RE.match(name) is None
        and "/" not in name
        and not name.endswith(_OBJECT_SUFFIXES)
    )


def _help_targets(build_dir: Path, *, timeout_s: int) -> list[str]:
    """Makefile generators: `cmake --build <dir> --target help` prints `... <target>`."""
    args = ["cmake", "--build", str(build_dir), "--target", "help"]
    result = run_command(args, cwd=build_dir, timeout_s=timeout_s)
    targets: list[str] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("...") and len(stripped) > 3:
            name = stripped[3:].strip().split(" ", 1)[0]
            if name:
                targets.append(name)
    return targets


def _ninja_targets(build_dir: Path, ninja: str, *, timeout_s: int) -> list[str]:
    """Ninja: its `help` lists only the outputs nothing else depends on (not the
    executables `all` depends on); `ninja -t targets all` lists every output with the
    rule that builds it, from which the CMake targets are read."""
    result = run_command([ninja, "-C", str(build_dir), "-t", "targets", "all"], cwd=build_dir,
                         timeout_s=timeout_s)  # fmt: skip
    if result.returncode != 0:
        tail = " | ".join((result.stdout + result.stderr).strip().splitlines()[-5:])
        raise ToolRunError(
            f"ninja -t targets failed in {build_dir}: {tail}", details={"build_dir": str(build_dir)}
        )
    targets: list[str] = []
    phony: set[str] = set()
    custom: list[str] = []
    for line in result.stdout.splitlines():
        output, sep, rule = line.rpartition(": ")
        if not sep:
            continue
        if output.startswith(_NINJA_OBJECT_ORDER):
            targets.append(output.removeprefix(_NINJA_OBJECT_ORDER))
        elif (linker := _NINJA_LINKER_RE.match(rule)) is not None:
            targets.append(linker.group("name"))
        elif rule == "phony" and "/" not in output:
            phony.add(output)
        elif rule == "CUSTOM_COMMAND" and (m := _NINJA_CUSTOM_RE.search(output)) is not None:
            custom.append(m.group("name"))
    return targets + [name for name in custom if name in phony]


def list_targets(build_dir: Path, *, timeout_s: int = 30) -> list[str]:
    """The project's own targets (executables, libraries, custom targets), sorted, under
    either generator: CMake's built-in and CTest dashboard targets and object files left
    out."""
    cache = read_cmake_cache(build_dir)
    if "Ninja" in cache.get("CMAKE_GENERATOR", ""):
        ninja = cache.get("CMAKE_MAKE_PROGRAM") or "ninja"
        names = _ninja_targets(build_dir, ninja, timeout_s=timeout_s)
    else:
        names = _help_targets(build_dir, timeout_s=timeout_s)
    return sorted({name for name in names if _is_project_target(name)})


def describe_project(
    root: Path,
    *,
    preset: str | None = None,
    preferred_build_dirs: Sequence[str] = (),
) -> ProjectInfo:
    """`cpp.targets`: presets, targets (of the selected build tree, if configured), state.

    Without a preset, the build tree is the first existing preferred one, if any.
    """
    presets = list_presets(root)
    build_dir: Path | None = None
    resolved_preset = preset
    targets: list[str] = []
    configured = False
    if preset is not None or any((root / d).is_dir() for d in preferred_build_dirs):
        build_dir, resolved_preset = select_build_dir(
            root, preset=preset, preferred_build_dirs=preferred_build_dirs
        )
        configured = (build_dir / "CMakeCache.txt").is_file()
        if configured:
            targets = list_targets(build_dir)
    return ProjectInfo(
        presets=presets,
        preset=resolved_preset,
        targets=targets,
        build_dir=str(build_dir) if build_dir is not None else None,
        configured=configured,
    )
