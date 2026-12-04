"""`cuda.resources`: each kernel's registers, stack, shared and local memory, spills.

Two sources:
- a binary (executable, library, object, fatbin): `cuobjdump --dump-resource-usage`, and
  the ELF's `.nv.info` for the register cap and `__launch_bounds__`. Fast, but a binary
  does not record spills (they show as a stack frame);
- a source file: its compile command from `compile_commands.json`, rerun into a scratch
  directory with `--resource-usage`, for ptxas' exact spill counts. Slow (one nvcc run).
"""

from __future__ import annotations

import json
import math
import re
import shlex
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from corelib.errors import NotFoundError, ValidationError

from cppdev.cuda.names import readable_names
from cppdev.cuda.refs import load_reference, reference_file, save_reference
from cppdev.cuda.schemas import KernelChange, KernelResources, ResourcesReport
from cppdev.diagnostics import parse_compiler_output
from cppdev.errors import ToolMissingError, ToolRunError
from cppdev.runner import run_command

_CUOBJDUMP_TIMEOUT_S = 120

_ARCH_RE = re.compile(r"^arch = (?P<arch>sm_\d+a?)\s*$")
_FUNCTION_RE = re.compile(r"^\s*Function (?P<name>\S+?):\s*$")
_USAGE_RE = re.compile(r"(?P<key>REG|STACK|SHARED|LOCAL):(?P<value>\d+)")
_INFO_SECTION_RE = re.compile(r"^\.nv\.info\.(?P<name>\S+)\s*$")
_ATTRIBUTE_RE = re.compile(r"^\s*Attribute:\s*(?P<attr>EIATTR_\w+)")
_VALUE_RE = re.compile(r"^\s*Value:\s*(?P<value>.*?)\s*$")

_PTXAS_ENTRY_RE = re.compile(r"Compiling entry function '(?P<name>[^']+)' for '(?P<arch>sm_\d+a?)'")
_PTXAS_PROPS_RE = re.compile(r"Function properties for (?P<name>\S+)")
_PTXAS_SPILL_RE = re.compile(
    r"(?P<stack>\d+) bytes stack frame, (?P<stores>\d+) bytes spill stores, "
    r"(?P<loads>\d+) bytes spill loads"
)
_PTXAS_USED_RE = re.compile(r"Used (?P<registers>\d+) registers")

# The register file of every architecture from Volta (7.0) to Hopper (9.0): 64 K 32-bit
# registers a multiprocessor, allocated per warp in units of 256, warps in groups of 4.
_REGISTERS_PER_SM = 65_536
_REGISTER_UNIT = 256
_WARP_GRANULARITY = 4
_HARDWARE_REGISTER_LIMIT = 255

# Compile flags the resource run rewrites (the output) or drops (dependency files).
_FLAGS_WITH_VALUE = ("-o", "--output-file", "-MF", "-MT", "-MQ", "--dependency-output")
_DEPFILE_FLAGS = ("-MD", "-MMD", "--generate-dependencies-with-compile")
_DROPPED_PREFIXES = ("-MF", "-MT", "-MQ", "--output-file=", "--dependency-output=")

_FIELDS = (
    "registers",
    "register_cap",
    "blocks_per_sm_by_registers",
    "stack_bytes",
    "shared_bytes",
    "local_bytes",
    "spill_store_bytes",
    "spill_load_bytes",
)


@dataclass
class _Raw:
    arch: str | None
    mangled: str
    usage: dict[str, int] = field(default_factory=dict)


def blocks_per_sm_by_registers(registers: int, threads: int, arch: str | None) -> int | None:
    """Resident blocks a multiprocessor's register file allows, the way the occupancy
    calculator counts them; `None` for an architecture outside 7.0–9.0."""
    capability = int(arch[3:5]) if arch and arch[3:5].isdigit() else None
    if capability is None or not 70 <= capability <= 90 or threads <= 0:
        return None
    per_warp = math.ceil(max(registers, 1) * 32 / _REGISTER_UNIT) * _REGISTER_UNIT
    warps = (_REGISTERS_PER_SM // per_warp) // _WARP_GRANULARITY * _WARP_GRANULARITY
    return warps // math.ceil(threads / 32)


def parse_resource_usage(text: str) -> list[_Raw]:
    """`cuobjdump --dump-resource-usage`: one entry per kernel per fatbin."""
    kernels: list[_Raw] = []
    arch: str | None = None
    pending: _Raw | None = None
    for line in text.splitlines():
        arch_match = _ARCH_RE.match(line.strip())
        if arch_match is not None:
            arch = arch_match.group("arch")
            continue
        function = _FUNCTION_RE.match(line)
        if function is not None:
            pending = _Raw(arch=arch, mangled=function.group("name"))
            continue
        if pending is not None and "REG:" in line:
            pending.usage = {
                m.group("key"): int(m.group("value")) for m in _USAGE_RE.finditer(line)
            }
            kernels.append(pending)
            pending = None
    return kernels


def parse_elf_info(text: str) -> dict[tuple[str | None, str], dict[str, int]]:
    """`cuobjdump -elf`'s `.nv.info.<kernel>` sections: `EIATTR_MAXREG_COUNT` (the cap
    ptxas compiled under) and `EIATTR_MAX_THREADS` (`__launch_bounds__`)."""
    info: dict[tuple[str | None, str], dict[str, int]] = {}
    arch: str | None = None
    current: dict[str, int] | None = None
    attribute: str | None = None
    for line in text.splitlines():
        arch_match = _ARCH_RE.match(line.strip())
        if arch_match is not None:
            arch, current = arch_match.group("arch"), None
            continue
        section = _INFO_SECTION_RE.match(line)
        if section is not None:
            current = info.setdefault((arch, section.group("name")), {})
            continue
        if line.startswith(".") and not line.startswith(".nv.info."):
            current = None  # another section: its attributes are not a kernel's
            continue
        if current is None:
            continue
        attr = _ATTRIBUTE_RE.match(line)
        if attr is not None:
            attribute = attr.group("attr")
            continue
        value = _VALUE_RE.match(line)
        if value is None or attribute is None:
            continue
        numbers = [int(v, 16) for v in value.group("value").split() if v.startswith("0x")]
        if attribute == "EIATTR_MAXREG_COUNT" and numbers:
            current["maxreg"] = numbers[0]
        elif attribute == "EIATTR_MAX_THREADS" and numbers:
            current["max_threads"] = math.prod(numbers)
        attribute = None
    return info


def parse_ptxas_spills(text: str) -> tuple[dict[tuple[str, str], tuple[int, int]], list[str]]:
    """nvcc `--resource-usage` output -> {(arch, kernel): (spill stores, spill loads)}, and
    the device functions (not kernels) that spill, as notes."""
    spills: dict[tuple[str, str], tuple[int, int]] = {}
    callee_notes: list[str] = []
    entry: tuple[str, str] | None = None
    props_for: str | None = None
    for line in text.splitlines():
        if (match := _PTXAS_ENTRY_RE.search(line)) is not None:
            entry = (match.group("arch"), match.group("name"))
            props_for = None
        elif (match := _PTXAS_PROPS_RE.search(line)) is not None:
            props_for = match.group("name")
        elif (match := _PTXAS_SPILL_RE.search(line)) is not None and props_for is not None:
            stores, loads = int(match.group("stores")), int(match.group("loads"))
            if entry is not None and props_for == entry[1]:
                spills[entry] = (stores, loads)
            elif stores or loads:
                callee_notes.append(f"{props_for}: {stores} bytes spill stores, {loads} loads")
            props_for = None
    return spills, callee_notes


def _cuobjdump(args: Sequence[str], path: Path) -> str:
    if shutil.which("cuobjdump") is None:
        raise ToolMissingError("cuobjdump not found on PATH", details={"tool": "cuobjdump"})
    result = run_command(
        ["cuobjdump", *args, str(path)], cwd=path.parent, timeout_s=_CUOBJDUMP_TIMEOUT_S
    )
    if result.returncode != 0:
        raise ToolRunError(
            f"cuobjdump {' '.join(args)} failed on {path.name}: {result.stderr.strip()[-500:]}",
            details={"path": str(path)},
        )
    return result.stdout + result.stderr


def _flags(kernel: KernelResources, *, stack_flag_bytes: int) -> list[str]:
    flags: list[str] = []
    if (kernel.spill_store_bytes or 0) + (kernel.spill_load_bytes or 0) > 0:
        flags.append("spills")
    if kernel.register_cap is not None and kernel.registers >= kernel.register_cap:
        flags.append("at_register_cap")
    if kernel.stack_bytes >= stack_flag_bytes:
        flags.append("stack_frame")
    return flags


def analyse_binary(
    path: Path,
    *,
    kernel_filter: str | None = None,
    spills: dict[tuple[str, str], tuple[int, int]] | None = None,
    stack_flag_bytes: int = 64,
) -> tuple[list[KernelResources], str | None]:
    """Every kernel of `path`, sorted by name; and a note when there is nothing to show."""
    usage_text = _cuobjdump(["--dump-resource-usage"], path)
    raws = parse_resource_usage(usage_text)
    if not raws:
        if "Fatbin nvvm code" in usage_text:
            return [], (
                f"{path.name} holds LTO-IR only (linked at run time, e.g. NVRTC/nvJitLink): "
                "no static resources exist; measure a run with cuda.kernel_metrics instead"
            )
        return [], f"no device code found in {path.name}"
    elf = parse_elf_info(_cuobjdump(["-elf"], path))
    names = readable_names(raw.mangled for raw in raws)
    pattern = re.compile(kernel_filter) if kernel_filter else None

    folded: dict[tuple[Any, ...], KernelResources] = {}
    for raw in raws:
        name = names[raw.mangled]
        if pattern is not None and not pattern.search(name):
            continue
        attrs = elf.get((raw.arch, raw.mangled), {})
        cap = attrs.get("maxreg")
        threads = attrs.get("max_threads")
        registers = raw.usage.get("REG", 0)
        spill = (spills or {}).get((raw.arch or "", raw.mangled))
        kernel = KernelResources(
            name=name,
            arch=raw.arch,
            registers=registers,
            register_cap=cap if cap is not None and cap < _HARDWARE_REGISTER_LIMIT else None,
            max_threads_per_block=threads,
            blocks_per_sm_by_registers=(
                blocks_per_sm_by_registers(registers, threads, raw.arch) if threads else None
            ),
            stack_bytes=raw.usage.get("STACK", 0),
            shared_bytes=raw.usage.get("SHARED", 0),
            local_bytes=raw.usage.get("LOCAL", 0),
            spill_store_bytes=spill[0] if spill is not None else None,
            spill_load_bytes=spill[1] if spill is not None else None,
        )
        kernel.flags = _flags(kernel, stack_flag_bytes=stack_flag_bytes)
        key = (raw.arch, name, *(getattr(kernel, f) for f in _FIELDS))
        if key in folded:
            folded[key].occurrences += 1  # the same template instantiated in several objects
        else:
            folded[key] = kernel
    kernels = sorted(folded.values(), key=lambda k: (k.name, k.arch or ""))
    note = None if kernels else f"no kernel of {path.name} matches {kernel_filter!r}"
    return kernels, note


def _compile_entry(build_dir: Path, source: Path) -> dict[str, Any]:
    database = build_dir / "compile_commands.json"
    if not database.is_file():
        raise NotFoundError(
            f"{database} not found: configure the CUDA tree first",
            details={"build_dir": str(build_dir)},
        )
    target = source.resolve()
    for entry in json.loads(database.read_text(encoding="utf-8")):
        file = Path(entry.get("file", ""))
        file = file if file.is_absolute() else Path(entry.get("directory", "")) / file
        if file.resolve() == target:
            return dict(entry)
    raise NotFoundError(
        f"{source.name} is not in compile_commands.json (a custom-command build such as an "
        "LTO fatbin has no entry): analyse the built binary instead",
        details={"source": str(source)},
    )


def resource_usage_command(entry: dict[str, Any], output: Path) -> list[str]:
    """The entry's nvcc command, writing to `output`, without dependency files, with
    `--resource-usage`."""
    raw_args = entry.get("arguments")
    args = list(raw_args) if isinstance(raw_args, list) else shlex.split(entry["command"])
    if not args or not Path(args[0]).name.startswith("nvcc"):
        raise ToolRunError(
            f"{entry.get('file')} is not compiled by nvcc ({args[0] if args else 'no command'})",
            details={"file": entry.get("file")},
        )
    rewritten: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        if arg in _FLAGS_WITH_VALUE:
            next(remaining, None)  # drop the flag's value too
            if arg in ("-o", "--output-file"):
                rewritten += ["-o", str(output)]
        elif arg not in _DEPFILE_FLAGS and not arg.startswith(_DROPPED_PREFIXES):
            rewritten.append(arg)
    return [*rewritten, "--resource-usage"]


def analyse_source(
    source: Path,
    *,
    build_dir: Path,
    root: Path,
    kernel_filter: str | None,
    timeout_s: int,
    niceness: int | None,
    stack_flag_bytes: int = 64,
) -> tuple[list[KernelResources], str | None]:
    """Recompiles `source` as the build does, into a scratch directory, for the spills."""
    entry = _compile_entry(build_dir, source)
    with tempfile.TemporaryDirectory(prefix="cppdev-resources-") as scratch:
        output = Path(scratch) / "resources.o"
        command = resource_usage_command(entry, output)
        result = run_command(
            command,
            cwd=Path(entry.get("directory", build_dir)),
            timeout_s=timeout_s,
            niceness=niceness,
        )
        text = result.stdout + result.stderr
        if result.returncode != 0 or not output.is_file():
            errors = parse_compiler_output(text, workspace_root=root).errors
            first = "; ".join(e.message for e in errors[:3]) or text.strip()[-300:]
            raise ToolRunError(
                f"compiling {source.name} failed: {first} (cuda.build gives every diagnostic)",
                details={"source": str(source)},
            )
        spills, callee_notes = parse_ptxas_spills(text)
        kernels, note = analyse_binary(
            output, kernel_filter=kernel_filter, spills=spills, stack_flag_bytes=stack_flag_bytes
        )
    if callee_notes:
        extra = "device functions that spill: " + "; ".join(callee_notes[:5])
        note = f"{note}; {extra}" if note else extra
    return kernels, note


def _key(kernel: dict[str, Any]) -> tuple[str, str]:
    return (str(kernel.get("arch")), str(kernel["name"]))


def compare_kernels(
    now: Sequence[KernelResources], reference: Sequence[dict[str, Any]]
) -> tuple[list[KernelChange], list[str], list[str]]:
    """What moved since the reference: changed kernels, added and removed names."""
    before = {_key(k): k for k in reference}
    after = {_key(k.model_dump()): k for k in now}
    changed: list[KernelChange] = []
    for key, kernel in after.items():
        old = before.get(key)
        if old is None:
            continue
        diff: dict[str, list[int | None]] = {}
        for name in _FIELDS:
            was, is_ = old.get(name), getattr(kernel, name)
            if was != is_ and not (name.startswith("spill") and (was is None or is_ is None)):
                diff[name] = [was, is_]
        if not diff:
            continue
        flags: list[str] = []
        if "registers" in diff:
            flags.append(
                "more_registers"
                if kernel.registers > (old["registers"] or 0)
                else "fewer_registers"
            )
        if "register_cap" in diff:
            flags.append("cap_changed")
        if "blocks_per_sm_by_registers" in diff and None not in diff["blocks_per_sm_by_registers"]:
            was_blocks, now_blocks = diff["blocks_per_sm_by_registers"]
            assert was_blocks is not None and now_blocks is not None
            flags.append("occupancy_down" if now_blocks < was_blocks else "occupancy_up")
        stores = diff.get("spill_store_bytes")
        if stores is not None and stores[0] is not None and stores[1] is not None:
            flags.append(
                "new_spills"
                if stores[0] == 0
                else "more_spills"
                if stores[1] > stores[0]
                else "fewer_spills"
            )
        changed.append(KernelChange(name=kernel.name, changes=diff, flags=flags))
    added = sorted(after[k].name for k in after.keys() - before.keys())
    removed = sorted(str(before[k]["name"]) for k in before.keys() - after.keys())
    return changed, added, removed


def kernel_resources(
    *,
    root: Path,
    build_dir: Path,
    binary: str | None,
    source: str | None,
    kernel_filter: str | None,
    compare_to: str | None,
    save_as: str | None,
    state_dir: str,
    timeout_s: int,
    niceness: int | None,
    stack_flag_bytes: int = 64,
) -> ResourcesReport:
    """`cuda.resources`. Exactly one of `binary` (relative to the build tree) or `source`
    (relative to the project root) names what to analyse."""
    if (binary is None) == (source is None):
        raise ValidationError(
            "give exactly one of binary (a built file) or source (a .cu file)",
            details={"binary": binary, "source": source},
        )
    if kernel_filter is not None:
        re.compile(kernel_filter)
    if binary is not None:
        path = Path(binary) if Path(binary).is_absolute() else build_dir / binary
        if not path.is_file():
            raise NotFoundError(f"{path} not found: build it first", details={"path": str(path)})
        kernels, note = analyse_binary(
            path, kernel_filter=kernel_filter, stack_flag_bytes=stack_flag_bytes
        )
        mode: Literal["binary", "source"] = "binary"
    else:
        assert source is not None
        path = Path(source) if Path(source).is_absolute() else root / source
        kernels, note = analyse_source(
            path,
            build_dir=build_dir,
            root=root,
            kernel_filter=kernel_filter,
            timeout_s=timeout_s,
            niceness=niceness,
            stack_flag_bytes=stack_flag_bytes,
        )
        mode = "source"

    report = ResourcesReport(
        ok=True,
        mode=mode,
        path=str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
        kernels=kernels,
        flagged=sum(1 for k in kernels if k.flags),
        note=note,
    )
    if compare_to is not None:
        payload = load_reference(reference_file(build_dir, state_dir, "resources", compare_to))
        changed, added, removed = compare_kernels(kernels, payload.get("kernels", []))
        report.changed = changed
        same_scope = (payload.get("path"), payload.get("kernel_filter")) == (
            report.path,
            kernel_filter,
        )
        if same_scope:
            report.added, report.removed = added, removed
        else:
            # A source run against a whole-library reference (or another filter): the
            # kernels outside the common scope were not added or removed, only not looked at.
            scope = payload.get("path", "?")
            if payload.get("kernel_filter"):
                scope += f", kernels matching {payload['kernel_filter']!r}"
            report.note = "; ".join(
                filter(
                    None,
                    [
                        report.note,
                        f"reference {compare_to!r} covers {scope}: only the "
                        f"{len(kernels) - len(added)} kernel(s) in both runs are compared",
                    ],
                )
            )
        report.reference = compare_to
    if save_as is not None:
        save_reference(
            reference_file(build_dir, state_dir, "resources", save_as),
            {
                "mode": mode,
                "path": report.path,
                "kernel_filter": kernel_filter,
                "kernels": [k.model_dump() for k in kernels],
            },
        )
        report.saved_as = save_as
    return report
