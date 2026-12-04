from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any

from codeintel.client import ClangdOptions
from codeintel.errors import IndexUnavailableError
from corelib.errors import AppError
from corelib.ids import new_id
from corelib.obs import ToolInvocation, record_tool_invocation
from corelib.time import utc_now
from mcp.server.mcpserver.exceptions import ToolError

from codeintel_mcp.policy import check_allowlisted, resolve_timeout_s, truncate_data
from codeintel_mcp.schemas import CodeintelConfig, McpServerConfig

_config: McpServerConfig | None = None
_tuning: CodeintelConfig | None = None


def init(config: McpServerConfig, tuning: CodeintelConfig | None = None) -> None:
    """Binds the process-wide server config and `configs/codeintel.yaml`. One `codeintel-mcp`
    server per process. Without `tuning` (tests), the defaults apply."""
    global _config, _tuning
    _config = config
    _tuning = tuning if tuning is not None else CodeintelConfig()


def tuning() -> CodeintelConfig:
    if _tuning is None:
        raise RuntimeError("codeintel_mcp.tools.dispatch.init() must be called before tuning()")
    return _tuning


def clangd_options() -> ClangdOptions:
    """`configs/codeintel.yaml`'s `clangd:` section, as the `codeintel` functions take it."""
    c = tuning().clangd
    return ClangdOptions(
        jobs=c.jobs,
        background_index_priority=c.background_index_priority,
        index_wait_s=c.index_wait_s,
        begin_grace_s=c.begin_grace_s,
    )


def compile_commands_dir(root: str, build_dir: str | None) -> Path:
    """`build_dir` under `root` if given, else the first preferred build dir that holds a
    `compile_commands.json` (quant-modeling: `build-cuda/`, its only tree on the server)."""
    base = Path(root)
    if build_dir is not None:
        path = Path(build_dir)
        return path if path.is_absolute() else base / path
    candidates = tuning().build.preferred_build_dirs
    for candidate in candidates:
        if (base / candidate / "compile_commands.json").is_file():
            return base / candidate
    raise IndexUnavailableError(
        "no build_dir given and none of the preferred build directories has a "
        "compile_commands.json; pass build_dir or configure one",
        details={"root": root, "preferred_build_dirs": list(candidates)},
    )


def _current_config() -> McpServerConfig:
    if _config is None:
        raise RuntimeError("codeintel_mcp.tools.dispatch.init() must be called before dispatch()")
    return _config


def dispatch(tool: str, run: Callable[[int], dict[str, Any]]) -> dict[str, Any]:
    """Shared cross-cutting logic for every `code.*` tool (M1, M4, M5, M6 of 03-INTERFACES.md §6.2).

    `run` receives the resolved per-tool timeout and returns the raw report as a dict.
    AppErrors become a `ToolError` the model can read and react to; anything else is left
    to propagate so the SDK logs the traceback and reports a generic failure (M3).
    """
    config = _current_config()
    check_allowlisted(config, tool)
    timeout_s = resolve_timeout_s(config, tool)
    started = perf_counter()
    try:
        data = run(timeout_s)
    except AppError as exc:
        _record(
            config, tool, started, status="error", error_code=exc.code, error_message=exc.message
        )
        raise ToolError(exc.message) from exc
    except Exception:
        _record(
            config, tool, started, status="error", error_code="INTERNAL_ERROR", error_message=None
        )
        raise
    payload, truncated = truncate_data(data, config.max_result_bytes)
    _record(config, tool, started, status="ok", error_code=None, error_message=None)
    return {"ok": True, "data": payload, "meta": {"truncated": truncated}}


def _record(
    config: McpServerConfig,
    tool: str,
    started: float,
    *,
    status: str,
    error_code: str | None,
    error_message: str | None,
) -> None:
    duration_ms = int((perf_counter() - started) * 1000)
    record_tool_invocation(
        ToolInvocation(
            id=new_id(),
            ts=utc_now(),
            server=config.name,
            tool=tool,
            args={},
            status=status,
            duration_ms=duration_ms,
            error_code=error_code,
            error_message=error_message,
            caller=None,
        )
    )
