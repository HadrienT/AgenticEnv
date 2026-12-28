"""What `agents/procedures/*.yaml` names in backticks exists: MCP tools, `qm` commands,
paths, and functions of the `quantmodeling` module. The quant-modeling half needs its
checkout (`QM_REPO`, default `~/quant-modeling`): CI has none and checks the rest."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from corelib.config import repo_root
from qmharness.cli import build_parser

_ROOT = repo_root()
_TARGET = Path(os.environ.get("QM_REPO", str(Path.home() / "quant-modeling")))
_TOOL = re.compile(r"(?:code|cpp|cuda|kb|mem|qm)\.[a-z_]+")
_PATH = re.compile(r"[A-Za-z_.][\w.-]*(?:/[\w.-]+)*/?")


def _references() -> Iterator[tuple[str, str]]:
    for path in sorted((_ROOT / "agents" / "procedures").glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        texts = [raw["description"], *raw["preconditions"], *raw.get("postconditions", [])]
        for step in raw["steps"]:
            texts += [step["objective"], step["verification"]]
        for text in texts:
            for quoted in re.findall(r"`([^`]+)`", text):
                yield path.name, quoted


def test_the_tools_named_are_served() -> None:
    served = {
        tool
        for config in (_ROOT / "configs" / "mcp").glob("*.yaml")
        for tool in yaml.safe_load(config.read_text(encoding="utf-8")).get("tools_allowlist", [])
    }
    named = {quoted for _, quoted in _references() if _TOOL.fullmatch(quoted)}
    assert named
    assert named <= served


def test_the_qm_commands_parse() -> None:
    commands = [quoted for _, quoted in _references() if quoted.startswith("uv run qm ")]
    assert commands
    for command in commands:
        # A placeholder (`<good run>`) is one argument.
        words = shlex.split(re.sub(r"<[^>]+>", "x", command))
        build_parser().parse_args(words[3:])


def test_the_paths_and_module_functions_exist() -> None:
    if not (_TARGET / "bindings" / "python").is_dir():
        pytest.skip("no quant-modeling checkout on this machine")
    bindings = "".join(p.read_text() for p in (_TARGET / "bindings" / "python").glob("*.cpp"))
    missing = []
    for name, quoted in _references():
        if quoted.startswith("quantmodeling."):
            known = f'"{quoted.removeprefix("quantmodeling.")}"' in bindings
        elif "/" in quoted and _PATH.fullmatch(quoted) or quoted == "CMakeLists.txt":
            known = (_ROOT / quoted).exists() or (_TARGET / quoted).exists()
        else:
            continue
        if not known:
            missing.append(f"{name}: {quoted}")
    assert missing == []
