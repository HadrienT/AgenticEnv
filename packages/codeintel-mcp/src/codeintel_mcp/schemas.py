from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class McpServerConfig(BaseModel):
    """Loaded from `configs/mcp/codeintel.yaml`. See 06-CONFIG.md `configs/mcp/<server>.yaml`."""

    name: str = "codeintel"
    transport: Literal["stdio", "streamable-http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8204
    default_timeout_s: int = 30
    max_result_bytes: int = 262_144
    tools_allowlist: list[str]
    per_tool_timeout_s: dict[str, int] = Field(default_factory=dict)


class ErrorEnvelope(BaseModel):
    code: str
    message: str
    details: dict[str, Any]
    retryable: bool


class ToolEnvelope(BaseModel):
    """The one response shape every tool returns (03-INTERFACES.md §6.1)."""

    ok: bool
    data: dict[str, Any] | None = None
    error: ErrorEnvelope | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class RegistryMatrixConfig(BaseModel):
    """`code.registry_matrix` needs to know the target repo's registration pattern (06-CONFIG.md:

    no hardcoded config value); loaded from `configs/codeintel.yaml`, never hardcoded in code.
    """

    function_names: list[str] = Field(default_factory=lambda: ["register_pricer"])
    key_enums: dict[str, str] = Field(
        default_factory=lambda: {
            "InstrumentKind": "instrument",
            "ModelKind": "model",
            "EngineKind": "engine",
        }
    )
    # Scanned when the caller passes no `paths`. Each file is parsed in full by clangd
    # (seconds for a heavy translation unit), so the whole tree is not a usable default:
    # quant-modeling registers every pricer in `src/pricers/registry.cpp`.
    default_paths: list[str] = Field(default_factory=lambda: ["."])


class ClangdConfig(BaseModel):
    """How `clangd` runs (`configs/codeintel.yaml`, `clangd:`). Unknown keys fail at startup:
    a misspelt `jobs` would otherwise leave the indexer on every core."""

    model_config = ConfigDict(extra="forbid")

    # clangd's `-j`, also the background indexer's worker count. None = every core; on
    # quant-modeling each worker holds a translation unit's AST (16 workers: ~5.4 GB peak).
    jobs: int | None = Field(default=None, ge=1)
    background_index_priority: Literal["background", "low", "normal"] | None = None
    # How long an index-dependent tool waits for clangd to load and update its index.
    index_wait_s: float = Field(default=120.0, gt=0)
    # How long to wait for clangd to start that work before warning.
    begin_grace_s: float = Field(default=5.0, gt=0)


class BuildDirsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Tried in order, relative to `root`, when a tool gets no `build_dir`: the first that
    # holds a `compile_commands.json` wins.
    preferred_build_dirs: list[str] = Field(default_factory=lambda: ["build"])


class CodeintelConfig(BaseModel):
    """Loaded from `configs/codeintel.yaml`."""

    model_config = ConfigDict(extra="forbid")

    registry_matrix: RegistryMatrixConfig = Field(default_factory=RegistryMatrixConfig)
    clangd: ClangdConfig = Field(default_factory=ClangdConfig)
    build: BuildDirsConfig = Field(default_factory=BuildDirsConfig)
