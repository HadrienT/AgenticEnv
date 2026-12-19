from __future__ import annotations

from collections.abc import Callable
from time import perf_counter
from typing import Any

import anyio
import anyio.abc
import anyio.to_thread
from corelib.errors import AppError
from corelib.ids import new_id
from corelib.obs import ToolInvocation, record_tool_invocation
from corelib.time import utc_now
from cppdev.config import CppdevConfig
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from cppdev_mcp.policy import check_allowlisted, resolve_timeout_s, truncate_data
from cppdev_mcp.schemas import McpServerConfig

_config: McpServerConfig | None = None
_tuning: CppdevConfig | None = None


def init(config: McpServerConfig, tuning: CppdevConfig | None = None) -> None:
    """Binds the process-wide server config and `configs/cppdev.yaml`'s build/test settings.

    One `cppdev-mcp` server per process (06-CONFIG.md). Without `tuning` (tests), the
    defaults apply: no parallelism cap, no `nice`.
    """
    global _config, _tuning
    _config = config
    _tuning = tuning if tuning is not None else CppdevConfig()


def _current_config() -> McpServerConfig:
    if _config is None:
        raise RuntimeError("cppdev_mcp.tools.dispatch.init() must be called before dispatch()")
    return _config


def tuning() -> CppdevConfig:
    """The `configs/cppdev.yaml` settings every tool applies (parallelism, nice, layout)."""
    if _tuning is None:
        raise RuntimeError("cppdev_mcp.tools.dispatch.init() must be called before tuning()")
    return _tuning


def dispatch(tool: str, run: Callable[[int], dict[str, Any]]) -> dict[str, Any]:
    """Shared cross-cutting logic for every `cpp.*` tool (M1, M4, M5, M6 of 03-INTERFACES.md §6.2).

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


def running(what: str, note: str = "") -> Callable[[float], str]:
    """The message of a heartbeat: `<what> running for 3 min 20 s<note>`."""

    def _describe(elapsed_s: float) -> str:
        minutes, seconds = divmod(int(elapsed_s), 60)
        return f"{what} running for {minutes} min {seconds:02d} s{note}"

    return _describe


async def dispatch_with_heartbeat(
    tool: str,
    run: Callable[[int], dict[str, Any]],
    ctx: Context | None,
    *,
    describe: Callable[[float], str],
    interval_s: float | None = None,
) -> dict[str, Any]:
    """`dispatch` for runs that can reach the client's idle limit (quant-modeling#670, #135).

    Claude Code aborts an MCP call that sends "no response or progress" for 30 minutes,
    whatever the server's own timeout; a `--pr` run of `cpp.affected` takes about an hour.
    The blocking run goes to a worker thread (as the SDK does for a sync tool) and, every
    `interval_s` (default: `heartbeat_s` of configs/cppdev.yaml), a progress notification
    (`progress` = seconds elapsed, `describe(elapsed)` as its message) tells the client the
    call is alive. Without a context, or when the client sent no progress token, the SDK
    drops the notifications and this is `dispatch`.
    """
    started = perf_counter()
    every_s = interval_s if interval_s is not None else tuning().heartbeat_s

    async def _heartbeat() -> None:
        if ctx is None:
            return
        while True:
            await anyio.sleep(every_s)
            elapsed = perf_counter() - started
            try:
                await ctx.report_progress(elapsed, None, describe(elapsed))
            except Exception:  # noqa: BLE001 -- a lost notification must not end the run
                continue

    outcome: dict[str, Any] = {}

    async def _work(tg: anyio.abc.TaskGroup) -> None:
        try:
            outcome["data"] = await anyio.to_thread.run_sync(lambda: dispatch(tool, run))
        except Exception as exc:  # re-raised below, outside the task group: unwrapped
            outcome["error"] = exc
        finally:
            tg.cancel_scope.cancel()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_heartbeat)
        tg.start_soon(_work, tg)
    if "error" in outcome:
        raise outcome["error"]
    data: dict[str, Any] = outcome["data"]
    return data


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
