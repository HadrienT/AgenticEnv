from __future__ import annotations

from corelib.errors import ConfigError, DependencyError


class ToolMissingError(ConfigError):
    """An external toolchain binary (ninja, clang-tidy, gcovr…) is not on `PATH`."""


class ProjectDiscoveryError(ConfigError):
    """`CMakePresets.json` is missing, unreadable, or names an unknown preset."""


class GpuUnavailableError(DependencyError):
    """`nvidia-smi` sees fewer GPUs than configured, or none at all."""


class GpuLockTimeoutError(DependencyError):
    """Another session's GPU run still held the GPU lock when the wait ran out."""


class ToolRunError(DependencyError):
    """A profiling or analysis tool (nsys, ncu, cuobjdump…) ran but produced no usable
    result; the message carries the tail of its output."""
