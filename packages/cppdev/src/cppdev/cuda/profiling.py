"""`cuda.profile` (nsys: where the GPU time goes) and `cuda.kernel_metrics` (ncu: why one
kernel is as fast as it is). Both return a short summary; the full report is kept under
the build tree for Nsight's GUI."""

from __future__ import annotations

import csv
import io
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from corelib.errors import NotFoundError

from cppdev.cuda.gpu import gpu_lock
from cppdev.cuda.names import strip_parameters
from cppdev.cuda.schemas import (
    ApiTime,
    KernelMetricsReport,
    KernelTime,
    ProfileReport,
    RuleFinding,
    TransferTime,
)
from cppdev.cuda.state import state_path
from cppdev.errors import ToolMissingError, ToolRunError
from cppdev.runner import run_command

_STATS_TIMEOUT_S = 300
_IMPORT_TIMEOUT_S = 600
_TOP_API_CALLS = 5
_MAX_RULE_MESSAGE = 300
_BOUND_PCT = 60.0
_STATS_REPORTS = (
    "cuda_gpu_kern_sum",
    "cuda_gpu_mem_time_sum",
    "cuda_gpu_mem_size_sum",
    "cuda_api_sum",
)


def _binary_path(build_dir: Path, binary: str) -> Path:
    path = Path(binary) if Path(binary).is_absolute() else build_dir / binary
    if not path.is_file():
        raise NotFoundError(
            f"{path} not found: build it first (cuda.build)", details={"path": str(path)}
        )
    return path


def _require(tool: str) -> None:
    if shutil.which(tool) is None:
        raise ToolMissingError(f"{tool} not found on PATH", details={"tool": tool})


def _tail(text: str, lines: int = 8) -> str:
    return " | ".join(line.strip() for line in text.strip().splitlines()[-lines:])


def _number(cell: str | None) -> float | None:
    if cell is None:
        return None
    try:
        return float(cell.replace(",", ""))
    except ValueError:
        return None


def _csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8", errors="replace"))))


# --- nsys -----------------------------------------------------------------------------------


def _find_importer(configured: str | None) -> Path | None:
    candidates = [Path(configured)] if configured else []
    nsys = shutil.which("nsys")
    if nsys is not None:
        for parent in Path(nsys).resolve().parents[:3]:
            candidates.append(parent / "host-linux-x64" / "QdstrmImporter")
    return next((c for c in candidates if c.is_file()), None)


def summarise_nsys_stats(
    stats_prefix: Path, *, top_kernels: int
) -> tuple[float, int, list[KernelTime], list[TransferTime], list[ApiTime]]:
    """`nsys stats --format csv --output <prefix>`' files -> total kernel time, distinct
    kernels, the top kernels, the transfers by kind, the top CUDA API calls."""
    kernels_csv = _csv(Path(f"{stats_prefix}_cuda_gpu_kern_sum.csv"))
    kernels = [
        KernelTime(
            name=strip_parameters(row["Name"]),
            total_ms=(_number(row.get("Total Time (ns)")) or 0.0) / 1e6,
            instances=int(_number(row.get("Instances")) or 0),
            avg_us=(_number(row.get("Avg (ns)")) or 0.0) / 1e3,
            pct=_number(row.get("Time (%)")) or 0.0,
        )
        for row in kernels_csv
    ]
    sizes = {
        row["Operation"]: _number(row.get("Total (MB)"))
        for row in _csv(Path(f"{stats_prefix}_cuda_gpu_mem_size_sum.csv"))
    }
    transfers = [
        TransferTime(
            operation=row["Operation"].strip("[]").removeprefix("CUDA "),
            count=int(_number(row.get("Count")) or 0),
            total_ms=(_number(row.get("Total Time (ns)")) or 0.0) / 1e6,
            total_mb=sizes.get(row["Operation"]),
        )
        for row in _csv(Path(f"{stats_prefix}_cuda_gpu_mem_time_sum.csv"))
    ]
    api = [
        ApiTime(
            name=row["Name"],
            calls=int(_number(row.get("Num Calls")) or 0),
            total_ms=(_number(row.get("Total Time (ns)")) or 0.0) / 1e6,
            pct=_number(row.get("Time (%)")) or 0.0,
        )
        for row in _csv(Path(f"{stats_prefix}_cuda_api_sum.csv"))[:_TOP_API_CALLS]
    ]
    total = sum(k.total_ms for k in kernels)
    return total, len(kernels), kernels[:top_kernels], transfers, api


def profile_timeline(
    *,
    build_dir: Path,
    binary: str,
    args: Sequence[str],
    top_kernels: int = 10,
    qdstrm_importer: str | None = None,
    state_dir: str = "cppdev",
    timeout_s: int = 900,
    niceness: int | None = None,
    lock_file: str | None = None,
    lock_wait_s: int = 600,
) -> ProfileReport:
    """`nsys profile --trace=cuda` on a run of `binary`, then `nsys stats`: the GPU time by
    kernel, the transfers, the costliest CUDA API calls."""
    _require("nsys")
    path = _binary_path(build_dir, binary)
    report_path = state_path(build_dir, state_dir, "reports", path.name, ".nsys-rep")
    with tempfile.TemporaryDirectory(prefix="cppdev-nsys-") as scratch:
        prefix = Path(scratch) / "profile"
        command = [
            "nsys", "profile", "--trace=cuda", "--sample=none", "--cpuctxsw=none",
            "--force-overwrite=true", "--output", str(prefix), str(path), *args,
        ]  # fmt: skip
        with gpu_lock(lock_file, wait_s=lock_wait_s, holder=f"cuda.profile {path.name}"):
            run = run_command(command, cwd=build_dir, timeout_s=timeout_s, niceness=niceness)
        rep, qdstrm = prefix.with_suffix(".nsys-rep"), prefix.with_suffix(".qdstrm")
        note = None
        if not rep.is_file() and qdstrm.is_file():
            # Debian's nsight-systems: `nsys profile` does not find its own importer.
            importer = _find_importer(qdstrm_importer)
            if importer is None:
                raise ToolRunError(
                    "nsys left a .qdstrm it could not import, and no QdstrmImporter was found "
                    "(set cuda.profile.qdstrm_importer)",
                    details={"qdstrm": str(qdstrm)},
                )
            imported = run_command(
                [str(importer), "-i", str(qdstrm)], cwd=Path(scratch), timeout_s=_IMPORT_TIMEOUT_S
            )
            if not rep.is_file():
                raise ToolRunError(
                    f"QdstrmImporter failed: {_tail(imported.stdout + imported.stderr)}",
                    details={"importer": str(importer)},
                )
            note = "report imported by cppdev (nsys did not find its importer)"
        if not rep.is_file():
            raise ToolRunError(
                f"nsys produced no report: {_tail(run.stdout + run.stderr)}",
                details={"binary": str(path)},
            )
        stats_prefix = Path(scratch) / "stats"
        stats = run_command(
            ["nsys", "stats", "--report", ",".join(_STATS_REPORTS), "--format", "csv",
             "--output", str(stats_prefix), "--force-export=true", str(rep)],
            cwd=Path(scratch),
            timeout_s=_STATS_TIMEOUT_S,
        )  # fmt: skip
        if stats.returncode != 0:
            raise ToolRunError(
                f"nsys stats failed: {_tail(stats.stdout + stats.stderr)}", details={}
            )
        total, distinct, top, transfers, api = summarise_nsys_stats(
            stats_prefix, top_kernels=top_kernels
        )
        shutil.copyfile(rep, report_path)
    if distinct == 0:
        note = "; ".join(filter(None, [note, "no kernel ran on the GPU"]))
    return ProfileReport(
        ok=run.returncode == 0 and distinct > 0,
        binary=str(path.relative_to(build_dir)) if path.is_relative_to(build_dir) else str(path),
        args=list(args),
        exit_code=run.returncode,
        duration_ms=run.duration_ms,
        kernel_time_ms=round(total, 3),
        kernels_distinct=distinct,
        top_kernels=top,
        transfers=transfers,
        api_calls=api,
        report_path=str(report_path),
        note=note,
    )


# --- ncu ------------------------------------------------------------------------------------

_METRICS: dict[tuple[str, str], str] = {
    ("GPU Speed Of Light Throughput", "Duration"): "duration",
    ("GPU Speed Of Light Throughput", "Compute (SM) Throughput"): "sm_throughput_pct",
    ("GPU Speed Of Light Throughput", "Memory Throughput"): "memory_throughput_pct",
    ("GPU Speed Of Light Throughput", "DRAM Throughput"): "dram_throughput_pct",
    ("GPU Speed Of Light Throughput", "L1/TEX Cache Throughput"): "l1_throughput_pct",
    ("GPU Speed Of Light Throughput", "L2 Cache Throughput"): "l2_throughput_pct",
    ("Occupancy", "Theoretical Occupancy"): "theoretical_occupancy_pct",
    ("Occupancy", "Achieved Occupancy"): "achieved_occupancy_pct",
    ("Launch Statistics", "Registers Per Thread"): "registers_per_thread",
    ("Launch Statistics", "Waves Per SM"): "waves_per_sm",
    (
        "Warp State Statistics",
        "Warp Cycles Per Issued Instruction",
    ): "warp_cycles_per_issued_instruction",
}
_LIMITS = {
    "Block Limit Registers": "registers",
    "Block Limit Shared Mem": "shared memory",
    "Block Limit Warps": "warps",
    "Block Limit SM": "blocks per SM",
}
_DURATION_TO_US = {"nsecond": 1e-3, "usecond": 1.0, "msecond": 1e3, "second": 1e6}


def summarise_ncu_csv(text: str) -> dict[str, object]:
    """`ncu --import <rep> --csv --page details --print-units base` -> the report's fields."""
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return {}
    fields: dict[str, object] = {
        "kernel": rows[0].get("Kernel Name", ""),
        "block_size": rows[0].get("Block Size"),
        "grid_size": rows[0].get("Grid Size"),
    }
    limits: dict[str, float] = {}
    findings: list[RuleFinding] = []
    for row in rows:
        section, metric = row.get("Section Name", ""), row.get("Metric Name", "")
        value = _number(row.get("Metric Value"))
        key = _METRICS.get((section, metric))
        if key == "duration" and value is not None:
            fields["duration_us"] = value * _DURATION_TO_US.get(row.get("Metric Unit", ""), 1e-3)
        elif key is not None:
            fields[key] = value
        elif section == "Occupancy" and metric in _LIMITS and value is not None:
            limits[_LIMITS[metric]] = value
        rule, severity = row.get("Rule Name"), row.get("Rule Type")
        message = " ".join((row.get("Rule Description") or "").split())
        if rule and severity in ("OPT", "WRN") and "could not be found" not in message:
            if len(message) > _MAX_RULE_MESSAGE:
                message = message[: _MAX_RULE_MESSAGE - 1] + "…"
            findings.append(
                RuleFinding(
                    rule=rule,
                    severity=severity,
                    estimated_speedup_pct=_number(row.get("Estimated Speedup")),
                    message=message,
                )
            )
    if limits:
        fields["occupancy_limiter"] = min(limits, key=lambda k: limits[k])
    findings.sort(key=lambda f: -(f.estimated_speedup_pct or 0.0))
    fields["findings"] = findings
    sm, memory = fields.get("sm_throughput_pct"), fields.get("memory_throughput_pct")
    if isinstance(sm, float) and isinstance(memory, float):
        if max(sm, memory) < _BOUND_PCT:
            fields["bound"] = "latency"
        else:
            fields["bound"] = "compute" if sm >= memory else "memory"
    return fields


def kernel_metrics(
    *,
    build_dir: Path,
    binary: str,
    args: Sequence[str],
    kernel: str,
    launch_skip: int,
    sections: Sequence[str],
    state_dir: str = "cppdev",
    timeout_s: int = 900,
    niceness: int | None = None,
    lock_file: str | None = None,
    lock_wait_s: int = 600,
) -> KernelMetricsReport:
    """`ncu` on one launch of the kernel whose demangled name matches `kernel` (a regex),
    after `launch_skip` launches of it: throughput, occupancy, what limits it."""
    _require("ncu")
    path = _binary_path(build_dir, binary)
    report_path = state_path(build_dir, state_dir, "reports", path.name, ".ncu-rep")
    command = [
        "ncu", "--kernel-name-base", "demangled", "--kernel-name", f"regex:{kernel}",
        "--launch-skip", str(launch_skip), "--launch-count", "1",
    ]  # fmt: skip
    for section in sections:
        command += ["--section", section]
    command += ["--export", str(report_path), "--force-overwrite", str(path), *args]
    with gpu_lock(lock_file, wait_s=lock_wait_s, holder=f"cuda.kernel_metrics {kernel}"):
        run = run_command(command, cwd=build_dir, timeout_s=timeout_s, niceness=niceness)
    if not report_path.is_file():
        output = run.stdout + run.stderr
        if "No kernels were profiled" in output:
            raise ToolRunError(
                f"no launch of a kernel matching {kernel!r} ran after skipping {launch_skip}: "
                f"the program may launch it {launch_skip} times or fewer (lower launch_skip), "
                "or the regex misses: it is matched against demangled names with template "
                "arguments, e.g. `void work<(int)1000>(double *)` (cuda.profile lists the "
                "kernels that ran and how many times)",
                details={"kernel": kernel, "launch_skip": launch_skip},
            )
        raise ToolRunError(
            f"ncu produced no report: {_tail(output)}", details={"binary": str(path)}
        )
    imported = run_command(
        [
            "ncu",
            "--import",
            str(report_path),
            "--csv",
            "--page",
            "details",
            "--print-units",
            "base",
        ],
        cwd=build_dir,
        timeout_s=_STATS_TIMEOUT_S,
    )
    fields = summarise_ncu_csv(imported.stdout)
    if not fields:
        raise ToolRunError(
            f"ncu --import gave no metrics: {_tail(imported.stdout + imported.stderr)}", details={}
        )
    return KernelMetricsReport.model_validate(
        {
            **fields,
            "ok": run.returncode == 0,
            "binary": str(path.relative_to(build_dir))
            if path.is_relative_to(build_dir)
            else str(path),
            "kernel": strip_parameters(str(fields.get("kernel", kernel))),
            "launch_skip": launch_skip,
            "report_path": str(report_path),
        }
    )
