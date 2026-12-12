"""Loads versioned test cases from `benchmarks/golden/*.yaml` (WP09 §6, §10).

A malformed case is a `CaseValidationError`, never silently skipped or ignored.

`inputs.market.chain_file` (production cases on an option chain) names a JSON file
next to the YAML, read into `inputs.market.chain`: one market serves many cases.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError as PydanticValidationError

from qmharness.errors import CaseValidationError
from qmharness.schemas import CaseSpec


def load_cases_from_file(path: Path) -> list[CaseSpec]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CaseValidationError(f"invalid YAML in {path}", details={"path": str(path)}) from exc
    if not isinstance(raw, list):
        raise CaseValidationError(
            f"{path} must contain a YAML list of cases", details={"path": str(path)}
        )
    cases: list[CaseSpec] = []
    chains: dict[str, Any] = {}
    for index, entry in enumerate(raw):
        market = (entry.get("inputs") or {}).get("market") if isinstance(entry, dict) else None
        if isinstance(market, dict) and "chain_file" in market:
            name = market.pop("chain_file")
            if name not in chains:
                try:
                    chains[name] = json.loads((path.parent / name).read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise CaseValidationError(
                        f"case at index {index} in {path}: cannot read {name}",
                        details={"path": str(path), "index": index},
                    ) from exc
            market["chain"] = chains[name]
        try:
            cases.append(CaseSpec.model_validate(entry))
        except PydanticValidationError as exc:
            raise CaseValidationError(
                f"malformed case at index {index} in {path}: {exc}",
                details={"path": str(path), "index": index},
            ) from exc
    return cases


# The literature corpus lists its documents in `sources.yaml`: not a list of cases.
_NOT_CASE_FILES = {"sources.yaml"}


def discover_golden_files(golden_dir: Path) -> list[Path]:
    return sorted(p for p in golden_dir.glob("*.yaml") if p.name not in _NOT_CASE_FILES)


def discover_case_files(golden_dir: Path, literature_dir: Path | None) -> list[Path]:
    """This repo's golden cases, plus the target repo's literature corpus
    (quant-modeling `tests/literature/`, blueprint WP 34) when it exists."""
    files = discover_golden_files(golden_dir)
    if literature_dir is not None and literature_dir.is_dir():
        files += discover_golden_files(literature_dir)
    return files


def load_cases(paths: list[Path]) -> list[CaseSpec]:
    cases: list[CaseSpec] = []
    for path in paths:
        cases.extend(load_cases_from_file(path))
    return cases
