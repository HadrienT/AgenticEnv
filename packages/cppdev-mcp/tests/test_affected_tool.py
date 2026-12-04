"""`cpp.affected` (issue #98) applies configs/cppdev.yaml: -j capped, nice, the GPU lock,
the script's path; and is allowlisted with a timeout long enough for a --pr run."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from corelib.config import repo_root
from cppdev.config import CppdevConfig
from cppdev.schemas import AffectedReport
from cppdev_mcp.schemas import McpServerConfig
from cppdev_mcp.server import build_server
from cppdev_mcp.tools import affected as affected_tool
from cppdev_mcp.tools import dispatch as dispatch_mod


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

    result = affected_tool.affected(root="/repo", pr=True)

    assert result["ok"] is True
    assert seen["root"] == Path("/repo") and seen["pr"] is True
    assert (seen["jobs"], seen["niceness"]) == (16, 15)
    assert seen["lock_file"] == "/tmp/cppdev-gpu.lock"  # noqa: S108
    assert seen["script"] == "scripts/test_affected.py"
    assert seen["timeout_s"] == 5400
    assert seen["max_failure_output_bytes"] < 262_144  # under the server's result cap


def test_a_requested_jobs_count_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch)

    affected_tool.affected(root="/repo", jobs=64)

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
