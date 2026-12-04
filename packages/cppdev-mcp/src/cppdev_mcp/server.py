from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cppdev.config import CppdevConfig
from mcp.server import MCPServer

from cppdev_mcp.schemas import McpServerConfig
from cppdev_mcp.tools import (
    analyze,
    bench,
    build,
    coverage,
    dispatch,
    format,
    sanitize,
    targets,
    test,
)

_DESCRIPTIONS: dict[str, str] = {
    "cpp.configure": "Run cmake --preset <preset> for the target C++ project, at low priority.",
    "cpp.build": (
        "Build a CMake target (or all) at low CPU priority with bounded parallelism; errors "
        "are returned whole, warnings capped. Omit preset to build the project's main tree "
        "(e.g. build-cuda/). Prefer it to running cmake --build in a shell."
    ),
    "cpp.test": (
        "Run ctest on a configured build at low priority with bounded parallelism; tests with "
        "a serial label (e.g. gpu) always run one at a time. Returns counts and parsed failures "
        "from JUnit. Omit preset and build_dir to use the project's main tree."
    ),
    "cpp.targets": (
        "List CMake presets, build targets, and configure state (of the project's main build "
        "tree when no preset is given)."
    ),
    "cpp.format_check": "Check clang-format compliance without rewriting files.",
    "cpp.tidy": "Run clang-tidy static analysis over the given source paths.",
    "cpp.sanitize": "Run an ASan/UBSan-instrumented binary and parse its findings.",
    "cpp.coverage": "Collect gcovr line/function coverage for a build directory.",
    "cpp.bench": "Run a Google Benchmark binary and compare against a reference.",
}

_HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "cpp.configure": build.configure,
    "cpp.build": build.build,
    "cpp.test": test.test,
    "cpp.targets": targets.targets,
    "cpp.format_check": format.format_check,
    "cpp.tidy": analyze.tidy,
    "cpp.sanitize": sanitize.sanitize,
    "cpp.coverage": coverage.coverage,
    "cpp.bench": bench.bench,
}


def build_server(config: McpServerConfig, tuning: CppdevConfig | None = None) -> MCPServer:
    """Registers only the tools listed in `config.tools_allowlist` (M1/M8 boundary).

    `tuning` is `configs/cppdev.yaml` (parallelism cap, nice, build layout); `main` always
    passes it.
    """
    dispatch.init(config, tuning)
    server = MCPServer(config.name)
    for name, handler in _HANDLERS.items():
        if name in config.tools_allowlist:
            server.tool(name=name, description=_DESCRIPTIONS[name])(handler)
    return server


def main() -> None:
    from corelib.config import load_yaml_config
    from corelib.mcp_http import run_server
    from cppdev.config import load_cppdev_config

    config = load_yaml_config("mcp/cppdev.yaml", McpServerConfig)
    server = build_server(config, load_cppdev_config())
    run_server(server, transport=config.transport, host=config.host, port=config.port)


if __name__ == "__main__":
    main()
