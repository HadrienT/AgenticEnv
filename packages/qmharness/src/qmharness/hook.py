"""Claude Code `Stop` hook for the target repo: `qm hook-stop` (WP09 §4).

A harness the agent has to remember to call is a harness nobody calls: over 72 Claude
Code sessions on quant-modeling, `qm_run` was used in one. This hook runs when a
session in the target repo is about to end its turn, and only acts if that session
edited the C++ the module is built from:

- module older than the C++ -> block once, asking for a rebuild and a run;
- module up to date -> run the `quick` mode (cached per module and per case set) and
  block if a case fails, listing the failures.

It never blocks twice in a row (`stop_hook_active`), so it cannot trap a session in a
loop, and its own errors never block: they become a message to the user.

Protocol (https://docs.claude.com/en/docs/claude-code/hooks): the session's JSON on
stdin; on stdout, `{"decision": "block", "reason": ...}` to make Claude continue, or
`{"systemMessage": ...}` to only inform the user; exit code 0 in both cases.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corelib.hashing import sha256_file
from pydantic import BaseModel

from qmharness.config import QmharnessConfig
from qmharness.driver import newest_source_mtime
from qmharness.errors import ModuleFingerprintError
from qmharness.loader import discover_case_files
from qmharness.report import summary_line
from qmharness.schemas import RunReport
from qmharness.session import locate_build, stale_warning

_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_MAX_LISTED_FAILURES = 15


@dataclass(frozen=True)
class HookOutcome:
    block_reason: str | None = None
    message: str | None = None

    def to_json(self) -> str:
        if self.block_reason is not None:
            return json.dumps({"decision": "block", "reason": self.block_reason})
        if self.message is not None:
            return json.dumps({"systemMessage": self.message})
        return "{}"


class HookState(BaseModel):
    """What the last hook call in this repo saw, so it neither nags nor reruns."""

    stale_notified_for: float | None = None
    run_key: str | None = None
    failures: list[str] = []
    summary: dict[str, int] = {}


def find_target_root(cwd: Path, config: QmharnessConfig) -> Path | None:
    """The enclosing repo that has the module's interpreter and sources, if any."""
    for candidate in (cwd, *cwd.parents):
        if (candidate / config.worker_python).exists() and all(
            (candidate / name).is_dir() for name in config.source_dirs
        ):
            return candidate
    return None


def edited_sources(transcript: Path, root: Path, source_dirs: Iterable[str]) -> list[str]:
    """Source files this session changed through Claude's edit tools (an edit made
    through a shell command is not seen)."""
    dirs = [(root / name).resolve() for name in source_dirs]
    found: list[str] = []
    try:
        lines = transcript.read_text(encoding="utf-8").splitlines()
    except OSError:
        return found
    for line in lines:
        if '"tool_use"' not in line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        content = entry.get("message", {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "tool_use"):
                continue
            if block.get("name") not in _EDIT_TOOLS:
                continue
            raw = block.get("input", {}).get("file_path") or block.get("input", {}).get(
                "notebook_path"
            )
            if not isinstance(raw, str):
                continue
            path = Path(raw).resolve()
            if any(path.is_relative_to(d) for d in dirs) and str(path) not in found:
                found.append(str(path))
    return found


def state_file(root: Path) -> Path:
    cache = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
    digest = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    return cache / "qmharness" / f"hook-{digest}.json"


def _load_state(path: Path) -> HookState:
    try:
        return HookState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return HookState()


def _save_state(path: Path, state: HookState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(state.model_dump_json(), encoding="utf-8")


def _cases_digest(golden_dir: Path, literature_dir: Path | None = None) -> str:
    digest = hashlib.sha256()
    for path in discover_case_files(golden_dir, literature_dir):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _newest_mtime(root: Path, dirs: Iterable[str]) -> float:
    newest = 0.0
    for name in dirs:
        for path in (root / name).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                newest = max(newest, path.stat().st_mtime)
    return newest


def _failure_text(state: HookState) -> str:
    """What the failures mean: a case that timed out has no price to be wrong."""
    wrong = len(state.failures) - state.summary.get("timeout", 0)
    parts = []
    if wrong > 0:
        parts.append(
            "These prices no longer match their reference (a published value or a formula "
            "from the literature, see each case's `source`)"
        )
    if wrong < len(state.failures):
        parts.append(
            "A case that timed out returned no price: it is not a wrong price, but a slower "
            "one or a loaded machine (compare its time alone, before and after the change)"
        )
    return ". ".join(parts)


def run_stop_hook(
    payload: dict[str, Any],
    *,
    config: QmharnessConfig,
    golden_dir: Path,
    run_quick: Callable[[Path], RunReport],
    harness_command: str,
) -> HookOutcome:
    cwd = Path(str(payload.get("cwd") or "."))
    root = find_target_root(cwd, config)
    transcript = payload.get("transcript_path")
    if root is None or not isinstance(transcript, str):
        return HookOutcome()
    edited = edited_sources(Path(transcript), root, config.trigger_dirs)
    if not edited:
        return HookOutcome()
    try:
        target = locate_build(root, config)
    except ModuleFingerprintError as exc:
        return HookOutcome(message=f"qmharness: cannot check the pricing code: {exc.message}")

    may_block = not payload.get("stop_hook_active", False)
    path = state_file(root)
    state = _load_state(path)

    if target.stale:
        sources_mtime = newest_source_mtime(root, config.source_dirs)
        if not may_block or state.stale_notified_for == sources_mtime:
            return HookOutcome(message=f"qmharness: not run, {stale_warning(config)}")
        state.stale_notified_for = sources_mtime
        _save_state(path, state)
        return HookOutcome(
            block_reason=(
                f"This session edited the pricing code ({len(edited)} file(s), e.g. "
                f"{Path(edited[0]).relative_to(root)}), and the quantmodeling module is "
                "older than the C++, so no price has been checked against the literature "
                "references yet. Rebuild the module from the repo root with "
                f"`{config.rebuild_hint}` (incremental), then run the harness: the "
                f"`qm_run` MCP tool, or `{harness_command}`. If the build fails because "
                "the work is unfinished, say so to the user and stop."
            )
        )

    literature_dir = root / config.literature_dir if config.literature_dir else None
    # The Python of the pricing path changes prices without changing the module.
    run_key = (
        f"{sha256_file(target.module_path)}:{_cases_digest(golden_dir, literature_dir)}:"
        f"{_newest_mtime(root, config.trigger_dirs)}"
    )
    if state.run_key != run_key:
        report = run_quick(root)
        state.run_key = run_key
        state.summary = report.summary
        state.failures = [
            f"{r.case_id}: {r.message}" for r in report.results if r.verdict == "fail"
        ]
        _save_state(path, state)
    summary = summary_line(state.summary)
    if not state.failures:
        return HookOutcome(message=f"qmharness quick: {summary}")
    listed = "\n".join(f"- {f}" for f in state.failures[:_MAX_LISTED_FAILURES])
    more = len(state.failures) - _MAX_LISTED_FAILURES
    if more > 0:
        listed += f"\n- ... and {more} more"
    if not may_block:
        return HookOutcome(message=f"qmharness quick: {summary}; still failing:\n{listed}")
    return HookOutcome(
        block_reason=(
            f"qmharness quick mode on the rebuilt module: {summary}. "
            f"{_failure_text(state)}:\n{listed}\n"
            "Find the cause before ending the turn. If the change of price is intended, "
            "explain why to the user; never edit a reference value or a tolerance without "
            "the maintainer's approval (WP09 §3.1)."
        )
    )
