"""Typed view of `configs/cppdev.yaml`. Loaded only at the MCP boundary (`cppdev_mcp.server`);
the functions in `cppdev.build`, `cppdev.test`… take plain keyword arguments and never read
YAML themselves (same convention as `qmharness.config`).

Every model forbids unknown keys: a misspelt setting (`paralellism_max`) must fail at startup,
not silently leave builds unbounded.
"""

from __future__ import annotations

from typing import Annotated

from corelib.config import load_yaml_config
from pydantic import BaseModel, ConfigDict, Field

# A ctest label name, spliced into a `-L`/`-LE` regular expression: keep it to characters
# that mean nothing in a regex (no `.`, which would match any character).
LabelName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DiagnosticsConfig(_Strict):
    # Warnings are truncated beyond this; errors never are.
    max_warnings: int = Field(default=20, ge=0)


class BuildConfig(_Strict):
    # Upper bound on `cmake --build --parallel` (and on vcpkg's port builds during
    # configure). A caller's `jobs` is capped to it. `None` leaves the generator's default
    # (Ninja: every core + 2), which is what starved the host's services on 2026-11-25.
    parallelism_max: int | None = Field(default=None, ge=1)
    # `nice -n` applied to configure, build and ctest. `None` = the server's own priority.
    nice: int | None = Field(default=None, ge=0, le=19)
    # Build directories, relative to the project root, used when the caller names no preset
    # and no build dir: the first one that exists wins (quant-modeling: `build-cuda/`, its
    # only build tree on the server, which also holds the CPU tests).
    preferred_build_dirs: list[str] = Field(default_factory=list)


class TestConfig(_Strict):
    __test__ = False  # not a pytest test class

    # ctest `-j` when the caller passes none; still capped by `build.parallelism_max`.
    jobs_default: int | None = Field(default=None, ge=1)
    # Tests carrying one of these labels always run with `-j1`, whatever the caller asks:
    # quant-modeling's `gpu` tests share two cards with `llama-server`.
    serial_labels: list[LabelName] = Field(default_factory=list)


class BenchConfig(_Strict):
    # Above this GPU utilisation, bench results are flagged `llama_server_busy`.
    gpu_busy_threshold_pct: float = Field(default=5.0, ge=0)
    # Regression if slower than the reference by more than this, unless the caller says.
    default_threshold_pct: float = Field(default=10.0, ge=0)


class CppdevConfig(_Strict):
    diagnostics: DiagnosticsConfig = Field(default_factory=DiagnosticsConfig)
    build: BuildConfig = Field(default_factory=BuildConfig)
    test: TestConfig = Field(default_factory=TestConfig)
    bench: BenchConfig = Field(default_factory=BenchConfig)


def load_cppdev_config() -> CppdevConfig:
    return load_yaml_config("cppdev.yaml", CppdevConfig)
