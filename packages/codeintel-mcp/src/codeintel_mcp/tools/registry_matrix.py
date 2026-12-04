from __future__ import annotations

from pathlib import Path
from typing import Any

from codeintel.registry_matrix import registry_matrix as run_registry_matrix
from codeintel.schemas import RegistryMatrixRequest

from codeintel_mcp.tools import dispatch as dispatch_mod
from codeintel_mcp.tools.dispatch import dispatch


def registry_matrix(
    root: str, paths: list[str] | None = None, max_results: int = 500, build_dir: str | None = None
) -> dict[str, Any]:
    """The real `(instrument, model, engine)` registration matrix, AST-extracted, never by regex.

    Without `paths`, scans `registry_matrix.default_paths` (configs/codeintel.yaml).
    """

    def _run(timeout_s: int) -> dict[str, Any]:
        config = dispatch_mod.tuning()
        report = run_registry_matrix(
            RegistryMatrixRequest(
                paths=paths or config.registry_matrix.default_paths, max_results=max_results
            ),
            root=Path(root),
            compile_commands_dir=dispatch_mod.compile_commands_dir(root, build_dir),
            options=dispatch_mod.clangd_options(),
            timeout_s=float(timeout_s),
            function_names=config.registry_matrix.function_names,
            key_enums=config.registry_matrix.key_enums,
        )
        return report.model_dump(mode="json")

    return dispatch("code.registry_matrix", _run)
