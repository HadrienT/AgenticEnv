from __future__ import annotations

from pathlib import Path
from typing import Any

from corelib.config import load_yaml_config, repo_root
from qmharness.config import QmharnessConfig
from qmharness.loader import discover_case_files, load_cases

from qmharness_mcp.tools.dispatch import dispatch


def list_cases(root: str, golden_dir: str | None = None) -> dict[str, Any]:
    """Lists every available case by product/family, without running anything (WP09 §7)."""

    def _run(timeout_s: int) -> dict[str, Any]:
        config = load_yaml_config("qmharness.yaml", QmharnessConfig)
        resolved_golden_dir = repo_root() / (golden_dir or config.golden_dir)
        literature_dir = Path(root) / config.literature_dir if config.literature_dir else None
        cases = load_cases(discover_case_files(resolved_golden_dir, literature_dir))
        return {"cases": [case.model_dump(mode="json") for case in cases]}

    return dispatch("qm.list_cases", _run)
