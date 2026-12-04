"""What the GPUs are doing, and one GPU run at a time across sessions.

The server's two V100s are shared with `llama-server` and the site's pricing service: a
GPU test may fail for lack of memory, a timing is meaningless while another job computes.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from cppdev.cuda.schemas import GpuProcess, GpuStatus
from cppdev.errors import GpuLockTimeoutError, GpuUnavailableError
from cppdev.runner import run_command

_QUERY_TIMEOUT_S = 15
_GPU_FIELDS = "index,uuid,name,utilization.gpu,memory.used,memory.total"
_APP_FIELDS = "gpu_uuid,pid,process_name,used_memory"


def _csv_rows(text: str) -> list[list[str]]:
    return [
        [cell.strip() for cell in line.split(",")] for line in text.splitlines() if line.strip()
    ]


def _number(cell: str) -> float | None:
    try:
        return float(cell)
    except ValueError:
        return None  # "[N/A]", "[Not Supported]"


def query_gpus() -> list[GpuStatus] | None:
    """Every GPU `nvidia-smi` lists, with the processes holding memory on it; `None`
    when `nvidia-smi` is missing or fails (no driver, no device)."""
    if shutil.which("nvidia-smi") is None:
        return None
    gpus = run_command(
        ["nvidia-smi", f"--query-gpu={_GPU_FIELDS}", "--format=csv,noheader,nounits"],
        cwd=Path.cwd(),
        timeout_s=_QUERY_TIMEOUT_S,
    )
    if gpus.returncode != 0:
        return None
    apps = run_command(
        ["nvidia-smi", f"--query-compute-apps={_APP_FIELDS}", "--format=csv,noheader,nounits"],
        cwd=Path.cwd(),
        timeout_s=_QUERY_TIMEOUT_S,
    )
    processes: dict[str, list[GpuProcess]] = {}
    if apps.returncode == 0:
        for row in _csv_rows(apps.stdout):
            if len(row) == 4 and row[1].isdigit():
                memory = _number(row[3])
                processes.setdefault(row[0], []).append(
                    GpuProcess(
                        pid=int(row[1]),
                        name=Path(row[2]).name,
                        memory_mib=int(memory) if memory is not None else None,
                    )
                )
    statuses: list[GpuStatus] = []
    for row in _csv_rows(gpus.stdout):
        if len(row) != 6 or not row[0].isdigit():
            continue
        used, total, utilization = _number(row[4]), _number(row[5]), _number(row[3])
        statuses.append(
            GpuStatus(
                index=int(row[0]),
                name=row[2],
                utilization_pct=utilization,
                memory_used_mib=int(used) if used is not None else None,
                memory_total_mib=int(total) if total is not None else None,
                processes=processes.get(row[1], []),
            )
        )
    return statuses


def sample_gpus(*, samples: int = 3, interval_s: float = 0.5) -> list[GpuStatus] | None:
    """`query_gpus`, with each GPU's utilisation the highest of `samples` readings
    `interval_s` apart: one reading can fall between two of another job's kernels."""
    first = query_gpus()
    if first is None:
        return None
    peak = {gpu.index: gpu.utilization_pct for gpu in first}
    for _ in range(samples - 1):
        time.sleep(interval_s)
        for gpu in query_gpus() or []:
            if gpu.utilization_pct is not None:
                previous = peak.get(gpu.index)
                peak[gpu.index] = max(previous or 0.0, gpu.utilization_pct)
    return [gpu.model_copy(update={"utilization_pct": peak.get(gpu.index)}) for gpu in first]


def busy_gpus(gpus: list[GpuStatus], *, threshold_pct: float) -> list[int]:
    """Indexes of the GPUs computing above `threshold_pct`."""
    return [
        gpu.index
        for gpu in gpus
        if gpu.utilization_pct is not None and gpu.utilization_pct > threshold_pct
    ]


def require_gpus(expected: int) -> list[GpuStatus]:
    """The GPUs, once `nvidia-smi` has shown at least `expected` of them."""
    gpus = query_gpus()
    if gpus is None:
        if expected == 0:
            return []
        raise GpuUnavailableError(
            f"nvidia-smi is missing or failed; {expected} GPU(s) expected",
            details={"expected": expected},
        )
    if len(gpus) < expected:
        seen = ", ".join(f"{g.index}: {g.name}" for g in gpus) or "none"
        raise GpuUnavailableError(
            f"{expected} GPU(s) expected, nvidia-smi lists {len(gpus)} ({seen})",
            details={"expected": expected, "visible": len(gpus)},
        )
    return gpus


@contextmanager
def gpu_lock(path: str | None, *, wait_s: int, holder: str) -> Iterator[None]:
    """Holds the host-wide GPU lock (an `flock` on `path`) for the duration of a GPU run.

    Waits up to `wait_s` for another session's run to finish. `path=None` locks nothing.
    The lock file names the current holder, which the timeout message repeats.
    """
    if path is None:
        yield
        return
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    current = lock_path.read_text(encoding="utf-8", errors="replace").strip()
                    raise GpuLockTimeoutError(
                        f"the GPUs are still in use by another cppdev run after {wait_s}s "
                        f"({current or 'holder unknown'}); retry later",
                        details={"lock_file": str(lock_path), "holder": current},
                    ) from None
                time.sleep(1.0)
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()}, {holder}, since {time.strftime('%H:%M:%S')}".encode())
        try:
            yield
        finally:
            os.ftruncate(fd, 0)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
