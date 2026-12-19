"""`cpp.affected` (issue #98) applies configs/cppdev.yaml: -j capped, nice, the GPU lock,
the script's path; and is allowlisted with a timeout long enough for a --pr run, with
progress notifications that keep the client from giving up on it (quant-modeling#670)."""

from __future__ import annotations

import asyncio
import inspect
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from corelib.config import repo_root
from corelib.errors import TimeoutError_
from cppdev.config import CppdevConfig
from cppdev.schemas import AffectedReport
from cppdev_mcp.policy import resolve_timeout_s
from cppdev_mcp.schemas import McpServerConfig
from cppdev_mcp.server import _HANDLERS, build_server
from cppdev_mcp.tools import affected as affected_tool
from cppdev_mcp.tools import dispatch as dispatch_mod
from mcp.server.mcpserver.exceptions import ToolError


def _load(path: str, model: Any) -> Any:
    return model.model_validate(yaml.safe_load((repo_root() / path).read_text(encoding="utf-8")))


@pytest.fixture(autouse=True)
def _server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatch_mod, "record_tool_invocation", lambda inv: None)
    dispatch_mod.init(
        _load("configs/mcp/cppdev.yaml", McpServerConfig),
        _load("configs/cppdev.yaml", CppdevConfig),
    )


def _capture(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(**kwargs: Any) -> AffectedReport:
        seen.update(kwargs)
        return AffectedReport(ok=True, exit_code=0)

    monkeypatch.setattr(affected_tool, "run_affected", fake)
    return seen


def test_the_shipped_settings_reach_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch)

    result = asyncio.run(affected_tool.affected(root="/repo", pr=True))

    assert result["ok"] is True
    assert seen["root"] == Path("/repo") and seen["pr"] is True
    assert (seen["jobs"], seen["niceness"]) == (16, 15)
    assert seen["lock_file"] == "/tmp/cppdev-gpu.lock"  # noqa: S108
    assert seen["script"] == "scripts/test_affected.py"
    assert seen["timeout_s"] == 7200  # above a cold-cache --pr run (~1 h)
    assert seen["max_failure_output_bytes"] < 262_144  # under the server's result cap


def test_a_requested_jobs_count_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch)

    asyncio.run(affected_tool.affected(root="/repo", jobs=64))

    assert seen["jobs"] == 24


def test_the_tool_is_served_with_root_as_its_only_required_argument() -> None:
    server = build_server(
        _load("configs/mcp/cppdev.yaml", McpServerConfig),
        _load("configs/cppdev.yaml", CppdevConfig),
    )
    tools = {t.name: t for t in asyncio.run(server.list_tools())}

    schema = tools["cpp.affected"].input_schema
    assert schema["required"] == ["root"]
    assert {"pr", "files", "commit_range", "dry_run"} <= set(schema["properties"])
    assert "ctx" not in schema["properties"]  # the SDK injects the context


_CLIENT_IDLE_LIMIT_S = 1800  # Claude Code aborts a call silent for that long (quant-modeling#670)


def test_the_heartbeat_comes_well_inside_the_clients_idle_limit() -> None:
    assert dispatch_mod.tuning().heartbeat_s <= _CLIENT_IDLE_LIMIT_S / 6


def test_every_tool_that_can_reach_the_idle_limit_reports_progress() -> None:
    """Issue #135: cuda.test had the limit itself as its timeout, and no progress."""
    config = _load("configs/mcp/cppdev.yaml", McpServerConfig)
    lock_wait_s = dispatch_mod.tuning().cuda.lock_wait_s  # waited before the run's own timeout

    silent = [
        tool
        for tool in config.tools_allowlist
        if resolve_timeout_s(config, tool) + (lock_wait_s if tool.startswith("cuda.") else 0)
        >= _CLIENT_IDLE_LIMIT_S
        and "ctx" not in inspect.signature(_HANDLERS[tool]).parameters
    ]

    assert silent == []


class _Ctx:
    def __init__(self) -> None:
        self.sent: list[tuple[float, float | None, str | None]] = []

    async def report_progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        self.sent.append((progress, total, message))


def _slow(seconds: float, data: dict[str, Any]) -> Any:
    def run(timeout_s: int) -> dict[str, Any]:
        time.sleep(seconds)
        return data

    return run


def test_progress_is_reported_while_the_run_goes_on() -> None:
    ctx = _Ctx()

    result = asyncio.run(
        dispatch_mod.dispatch_with_heartbeat(
            "cpp.affected",
            _slow(0.35, {"ok": True}),
            ctx,  # type: ignore[arg-type]
            interval_s=0.05,
            describe=lambda elapsed: f"running for {elapsed:.2f} s",
        )
    )

    assert result["ok"] is True and result["data"] == {"ok": True}
    assert len(ctx.sent) >= 3
    progress = [p for p, _, _ in ctx.sent]
    assert progress == sorted(progress) and len(set(progress)) == len(progress)
    assert all(m is not None and m.startswith("running for") for _, _, m in ctx.sent)
    sent = len(ctx.sent)
    time.sleep(0.15)
    assert len(ctx.sent) == sent  # the heartbeat stops with the run


def test_an_error_reaches_the_client_unwrapped_and_stops_the_heartbeat() -> None:
    def boom(timeout_s: int) -> dict[str, Any]:
        time.sleep(0.12)
        raise TimeoutError_("timed out after 7200 s", details={})

    ctx = _Ctx()
    with pytest.raises(ToolError, match="timed out after 7200 s"):
        asyncio.run(
            dispatch_mod.dispatch_with_heartbeat(
                "cpp.affected",
                boom,
                ctx,  # type: ignore[arg-type]
                interval_s=0.05,
                describe=str,
            )
        )
    assert ctx.sent


def test_a_failing_notification_does_not_end_the_run() -> None:
    class _Broken(_Ctx):
        async def report_progress(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("stream closed")

    result = asyncio.run(
        dispatch_mod.dispatch_with_heartbeat(
            "cpp.affected",
            _slow(0.15, {"ok": True}),
            _Broken(),  # type: ignore[arg-type]
            interval_s=0.03,
            describe=str,
        )
    )
    assert result["data"] == {"ok": True}


def test_without_a_context_the_run_still_returns() -> None:
    result = asyncio.run(
        dispatch_mod.dispatch_with_heartbeat(
            "cpp.affected", lambda timeout_s: {"t": timeout_s}, None, interval_s=0.01, describe=str
        )
    )
    assert result["data"] == {"t": 7200}
