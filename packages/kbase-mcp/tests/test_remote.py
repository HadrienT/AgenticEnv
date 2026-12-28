"""The knowledge base published as a Claude connector (docs/remote-kbase.md)."""

from __future__ import annotations

import asyncio
import re

import yaml
from corelib.config import repo_root
from kbase_mcp.schemas import McpServerConfig
from kbase_mcp.server import _HANDLERS, build_server


def _config(name: str) -> McpServerConfig:
    raw = yaml.safe_load((repo_root() / "configs" / "mcp" / name).read_text())
    return McpServerConfig.model_validate(raw)


def test_the_connector_publishes_portable_names_and_read_only_hints() -> None:
    config = _config("kbase-remote.yaml")
    tools = asyncio.run(build_server(config, dotted_names=False).list_tools())

    assert {t.name for t in tools} == {n.replace(".", "_") for n in config.tools_allowlist}
    for tool in tools:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool.name)
        hints = tool.model_dump(by_alias=True)["annotations"]
        assert hints["readOnlyHint"] is True
        assert hints["destructiveHint"] is False


def test_local_clients_keep_the_dotted_names() -> None:
    config = _config("kbase.yaml")
    tools = asyncio.run(build_server(config).list_tools())
    assert {t.name for t in tools} == set(config.tools_allowlist) == set(_HANDLERS)


def test_the_two_servers_do_not_share_a_port() -> None:
    ports = [
        yaml.safe_load(p.read_text())["port"] for p in (repo_root() / "configs/mcp").glob("*.yaml")
    ]
    assert len(ports) == len(set(ports))
