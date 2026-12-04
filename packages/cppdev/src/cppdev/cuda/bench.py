"""`cuda.bench`: the project's GPU benchmarks, timed and compared against a saved run.

The hpc-finance loop in one tool: measure, change one thing, prove the numbers did not
move, record the gain. Each benchmark prints a text table; `configs/cppdev.yaml` says how
to read its rows (`CudaBenchSpec`): timings are compared with a threshold, results
(prices, standard errors, risk vectors) must not move at all.
"""

from __future__ import annotations

import os
import re
import statistics
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from corelib.errors import NotFoundError, TimeoutError_, ValidationError

from cppdev.config import CudaBenchSpec
from cppdev.cuda.gpu import busy_gpus, gpu_lock, sample_gpus
from cppdev.cuda.refs import load_reference, reference_file, save_reference
from cppdev.cuda.schemas import (
    BenchDumpChange,
    BenchReport,
    BenchRun,
    BenchTime,
    BenchValueChange,
    GpuStatus,
)
from cppdev.runner import run_command

_TO_MS = {"ns": 1e-6, "us": 1e-3, "ms": 1.0, "s": 1e3}
_NUMBER_RE = re.compile(
    r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[-+]?(?:inf|nan)", re.IGNORECASE
)
_OUTPUT_HEAD_LINES = 6
# A GPU that reads busy is sampled again this many times, this far apart, before the run
# is refused (see `_settled_load`).
_SETTLE_TRIES = 3
_SETTLE_S = 2.0


@dataclass
class Measurement:
    """What one run of one benchmark printed: timings (ms) and result values (text)."""

    times: dict[str, float] = field(default_factory=dict)
    values: dict[str, str] = field(default_factory=dict)
    dumps: dict[str, list[str]] = field(default_factory=dict)


def parse_bench_output(output: str, spec: CudaBenchSpec) -> Measurement:
    """Reads every configured row kind in `output`. A name printed twice (the same row in
    two sections) gets `#2`, `#3`… in order of appearance."""
    compiled = [(re.compile(row.pattern), row) for row in spec.rows]
    seen: Counter[str] = Counter()
    measured = Measurement()

    def unique(name: str) -> str:
        seen[name] += 1
        return name if seen[name] == 1 else f"{name} #{seen[name]}"

    for line in output.splitlines():
        for pattern, row in compiled:
            match = pattern.search(line)
            if match is None:
                continue
            groups = {k: (v if v is not None else "") for k, v in match.groupdict().items()}
            case = row.case.format(**groups).strip()
            for group, unit in row.times.items():
                try:
                    ms = float(groups[group]) * _TO_MS[unit]
                    # Rounded past the printed digits: 8.181 s is 8181 ms, not 8180.999…
                    measured.times[unique(f"{case}: {group}")] = round(ms, 6)
                except ValueError:
                    continue  # e.g. "-" where a column was skipped
            for group in row.values:
                measured.values[unique(f"{case}: {group}")] = groups[group]
    return measured


def read_dumps(directory: Path) -> dict[str, list[str]]:
    """Every number of every file the benchmark wrote, as printed."""
    return {
        path.name: _NUMBER_RE.findall(path.read_text(encoding="utf-8", errors="replace"))
        for path in sorted(directory.iterdir())
        if path.is_file()
    }


def _rel_diff(now: str, reference: str) -> float | None:
    try:
        a, b = float(now), float(reference)
    except ValueError:
        return None
    if a == b:
        return 0.0
    scale = max(abs(a), abs(b))
    return abs(a - b) / scale if scale else 0.0


def _moved(now: str, reference: str, tolerance: float) -> tuple[bool, float | None]:
    if now == reference:
        return False, 0.0
    rel = _rel_diff(now, reference)
    if rel is None:
        return True, None  # not numbers: any difference counts
    return rel > tolerance, rel


def compare_values(
    now: Mapping[str, str], reference: Mapping[str, str], tolerance: float
) -> list[BenchValueChange]:
    changes: list[BenchValueChange] = []
    for name, value in now.items():
        if name not in reference:
            continue
        moved, rel = _moved(value, reference[name], tolerance)
        if moved:
            changes.append(
                BenchValueChange(name=name, now=value, reference=reference[name], rel_diff=rel)
            )
    return changes


def compare_dumps(
    now: Mapping[str, Sequence[str]], reference: Mapping[str, Sequence[str]], tolerance: float
) -> list[BenchDumpChange]:
    changes: list[BenchDumpChange] = []
    for name, values in now.items():
        before = reference.get(name)
        if before is None:
            continue
        changed, worst = 0, 0.0
        if len(before) != len(values):
            changes.append(
                BenchDumpChange(
                    file=name, values=len(values), changed=len(values), max_rel_diff=None
                )
            )
            continue
        for a, b in zip(values, before, strict=True):
            moved, rel = _moved(a, b, tolerance)
            if moved:
                changed += 1
                worst = max(worst, rel if rel is not None else float("inf"))
        if changed:
            changes.append(
                BenchDumpChange(file=name, values=len(values), changed=changed, max_rel_diff=worst)
            )
    return changes


def _median_times(runs: Sequence[Measurement]) -> dict[str, float]:
    names = list(dict.fromkeys(name for run in runs for name in run.times))
    return {
        name: statistics.median(run.times[name] for run in runs if name in run.times)
        for name in names
    }


def _nondeterministic(runs: Sequence[Measurement], tolerance: float) -> list[str]:
    """Results that differ between the repeats of one call: a deterministic build gives
    the same bits run after run (hpc-finance rule 1)."""
    first, flagged = runs[0], []
    for other in runs[1:]:
        flagged += [c.name for c in compare_values(other.values, first.values, tolerance)]
        flagged += [f"dump {c.file}" for c in compare_dumps(other.dumps, first.dumps, tolerance)]
    return list(dict.fromkeys(flagged))


def _run_once(
    path: Path,
    args: Sequence[str],
    spec: CudaBenchSpec,
    *,
    cwd: Path,
    timeout_s: int,
    niceness: int | None,
) -> tuple[Measurement, int, int, str]:
    env: dict[str, str] | None = None
    with tempfile.TemporaryDirectory(prefix="cppdev-bench-") as scratch:
        if spec.dump_env is not None:
            env = {**os.environ, spec.dump_env: scratch}
        result = run_command(
            [str(path), *args], cwd=cwd, timeout_s=timeout_s, env=env, niceness=niceness
        )
        measured = parse_bench_output(result.stdout, spec)
        if spec.dump_env is not None:
            measured.dumps = read_dumps(Path(scratch))
    return measured, result.returncode, result.duration_ms, result.stdout + result.stderr


def _settled_load(threshold_pct: float) -> tuple[list[GpuStatus], list[int]]:
    """The GPUs and those busy above `threshold_pct`, once the load has had time to
    settle: `nvidia-smi`'s utilisation covers its last sampling window, so right after a
    benchmark ends its own GPU still reads busy. A GPU counts as busy only while it stays
    so across `_SETTLE_TRIES` samplings `_SETTLE_S` apart: another job's load persists."""
    gpus = sample_gpus() or []
    busy = busy_gpus(gpus, threshold_pct=threshold_pct)
    for _ in range(_SETTLE_TRIES):
        if not busy:
            break
        time.sleep(_SETTLE_S)
        gpus = sample_gpus() or []
        busy = busy_gpus(gpus, threshold_pct=threshold_pct)
    return gpus, busy


def _head(output: str) -> str:
    return " | ".join(line.strip() for line in output.strip().splitlines()[:_OUTPUT_HEAD_LINES])


def run_benches(
    *,
    build_dir: Path,
    specs: Mapping[str, CudaBenchSpec],
    benches: Sequence[str] | None,
    args: Sequence[str] | None,
    repeat: int,
    threshold_pct: float,
    value_rel_tolerance: float,
    busy_threshold_pct: float,
    allow_busy: bool,
    compare_to: str | None,
    save_as: str | None,
    state_dir: str,
    timeout_s: int,
    niceness: int | None,
    lock_file: str | None,
    lock_wait_s: int,
) -> BenchReport:
    """Runs the selected benchmarks (all configured ones by default) one after the other,
    each `repeat` times, under the GPU lock, after checking that no GPU is busy."""
    names = list(benches) if benches else list(specs)
    unknown = [n for n in names if n not in specs]
    if unknown or not names:
        raise ValidationError(
            f"unknown benchmark(s) {unknown}; configured: {', '.join(specs) or 'none'}",
            details={"unknown": unknown, "configured": list(specs)},
        )
    if args is not None and len(names) != 1:
        raise ValidationError("args apply to one benchmark: name it in benches", details={})
    if repeat < 1:
        raise ValidationError("repeat must be at least 1", details={"repeat": repeat})
    paths = {name: build_dir / name for name in names}
    missing = [str(p) for p in paths.values() if not p.is_file()]
    if missing:
        raise NotFoundError(
            f"not built: {', '.join(missing)} (cuda.build)", details={"missing": missing}
        )
    reference: dict[str, Any] | None = None
    if compare_to is not None:
        reference = load_reference(reference_file(build_dir, state_dir, "bench", compare_to))

    report = BenchReport(ok=False, repeat=repeat, threshold_pct=threshold_pct, reference=compare_to)
    deadline = time.monotonic() + timeout_s
    saved: dict[str, Any] = {}
    with gpu_lock(lock_file, wait_s=lock_wait_s, holder=f"cuda.bench {', '.join(names)}"):
        for name in names:
            gpus, busy = _settled_load(busy_threshold_pct)
            if not report.gpus:
                report.gpus = gpus
            if busy and not allow_busy:
                report.busy_gpus = busy
                report.note = (
                    f"GPU(s) {busy} busy above {busy_threshold_pct}% before {name}: timings would "
                    "be meaningless (see gpus); retry when idle, or pass allow_busy"
                )
                break
            report.busy_gpus = sorted(set(report.busy_gpus) | set(busy))
            spec = specs[name]
            run_args = list(args) if args is not None else list(spec.args)
            runs: list[Measurement] = []
            run = BenchRun(bench=name, args=run_args, exit_code=0, duration_ms=0, measurements=0)
            for _ in range(repeat):
                remaining = int(deadline - time.monotonic())
                if remaining <= 0:
                    raise TimeoutError_(
                        f"cuda.bench ran out of its {timeout_s}s before {name} finished",
                        details={"bench": name},
                    )
                measured, code, duration, output = _run_once(
                    paths[name],
                    run_args,
                    spec,
                    cwd=build_dir,
                    timeout_s=remaining,
                    niceness=niceness,
                )
                run.duration_ms += duration
                if code != 0:
                    run.exit_code, run.error = code, f"exit code {code}: {_head(output)}"
                    break
                if not measured.times and not measured.values:
                    run.error = (
                        "no output line matched the configured rows (has the output format "
                        f"changed?): {_head(output)}"
                    )
                    break
                runs.append(measured)
            report.runs.append(run)
            if not runs or run.error is not None:
                continue

            times = _median_times(runs)
            values, dumps = runs[0].values, runs[0].dumps
            run.measurements = len(times) + len(values)
            run.nondeterministic = _nondeterministic(runs, value_rel_tolerance)
            saved[name] = {"args": run_args, "times": times, "values": values, "dumps": dumps}
            before = reference.get("benches", {}).get(name) if reference is not None else None
            for metric, ms in times.items():
                entry = BenchTime(name=metric, ms=round(ms, 4))
                ref_ms = before["times"].get(metric) if before else None
                if ref_ms:
                    entry.reference_ms = round(ref_ms, 4)
                    entry.change_pct = round((ms - ref_ms) / ref_ms * 100, 2)
                    entry.regression = ms > ref_ms * (1 + threshold_pct / 100)
                run.times.append(entry)
            if before:
                run.value_changes = compare_values(
                    values, before.get("values", {}), value_rel_tolerance
                )
                run.dump_changes = compare_dumps(
                    dumps, before.get("dumps", {}), value_rel_tolerance
                )
                run.values_compared = sum(1 for v in values if v in before.get("values", {}))
                run.missing = sorted(
                    (set(before.get("times", {})) - set(times))
                    | (set(before.get("values", {})) - set(values))
                )
                if before.get("args") != run_args:
                    run.error = (
                        f"reference ran with args {before.get('args')}, this run with {run_args}"
                    )
            elif reference is not None:
                run.error = f"reference {compare_to!r} has no run of {name}"

    report.regressions = sum(1 for r in report.runs for t in r.times if t.regression)
    report.values_moved = sum(len(r.value_changes) + len(r.dump_changes) for r in report.runs)
    report.ok = (
        not report.note
        and len(report.runs) == len(names)
        and all(r.error is None and not r.nondeterministic and not r.missing for r in report.runs)
        and report.regressions == 0
        and report.values_moved == 0
    )
    if save_as is not None and saved and not report.note:
        save_reference(
            reference_file(build_dir, state_dir, "bench", save_as),
            {
                "benches": saved,
                "repeat": repeat,
                "gpus": [g.name for g in report.gpus],
                "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
            },
        )
        report.saved_as = save_as
    return report
