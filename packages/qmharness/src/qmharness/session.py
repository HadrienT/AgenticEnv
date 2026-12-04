"""One `qm.run` against a real build: what the CLI, the MCP tool and the hook share."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from corelib.config import repo_root

from qmharness.config import QmharnessConfig
from qmharness.driver import (
    SubprocessQuantModelingClient,
    build_fingerprint,
    extension_suffix,
    find_module_file,
    newest_source_mtime,
)
from qmharness.errors import ModuleFingerprintError
from qmharness.loader import discover_golden_files, load_cases
from qmharness.runner import run
from qmharness.schemas import RunMode, RunReport


@dataclass(frozen=True)
class TargetBuild:
    """The module a run loads, the interpreter that loads it, and whether it is older
    than the sources it is compiled from."""

    python: Path
    module_path: Path
    stale: bool


def locate_build(root: Path, config: QmharnessConfig, build_dir: str | None = None) -> TargetBuild:
    python = root / config.worker_python
    if not python.is_file():
        raise ModuleFingerprintError(
            f"no interpreter at {config.worker_python} in the target repo",
            details={"root": str(root), "worker_python": config.worker_python},
        )
    module_path = find_module_file(root / (build_dir or config.build_dir), extension_suffix(python))
    stale = newest_source_mtime(root, config.source_dirs) > module_path.stat().st_mtime
    return TargetBuild(python=python, module_path=module_path, stale=stale)


def stale_warning(config: QmharnessConfig) -> str:
    return (
        "the module is older than the C++ sources: this run tests the previous build, "
        f"not the code on disk. Rebuild it from the target repo with `{config.rebuild_hint}`."
    )


def run_build(
    root: Path,
    *,
    config: QmharnessConfig,
    mode: RunMode,
    timeout_s: float,
    build_dir: str | None = None,
    preset: str | None = None,
    golden_dir: str | None = None,
) -> RunReport:
    """Goldens live in this repo, next to the harness: `quant-modeling` stays free of it."""
    resolved_build_dir = root / (build_dir or config.build_dir)
    target = locate_build(root, config, build_dir)
    fingerprint = build_fingerprint(
        root, resolved_build_dir, preset or config.build_preset, module_path=target.module_path
    )
    cases = load_cases(discover_golden_files(repo_root() / (golden_dir or config.golden_dir)))
    client = SubprocessQuantModelingClient(
        target.module_path, config.api, python=target.python, target_root=root
    )
    try:
        report = run(cases, mode=mode, client=client, fingerprint=fingerprint, timeout_s=timeout_s)
    finally:
        client.close()
    if target.stale:
        report.warnings.append(stale_warning(config))
    return report
