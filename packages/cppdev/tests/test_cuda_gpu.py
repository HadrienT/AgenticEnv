"""GPU discovery and the host-wide GPU lock behind every `cuda.*` run (issue #99)."""

from __future__ import annotations

import multiprocessing
import time
from pathlib import Path

import cppdev.cuda.gpu as gpu_mod
import pytest
from cppdev.cuda.gpu import busy_gpus, gpu_lock, query_gpus, require_gpus
from cppdev.errors import GpuLockTimeoutError, GpuUnavailableError
from cppdev.runner import CommandResult

# Real `nvidia-smi --format=csv,noheader,nounits` output from the dev host (UUIDs shortened).
_GPU_CSV = (
    "0, GPU-aaa, Tesla V100-PCIE-32GB, 0, 1535, 32768\n"
    "1, GPU-bbb, Tesla V100-PCIE-32GB, 87, 845, 32768\n"
)
_APPS_CSV = (
    "GPU-aaa, 4242, /usr/local/bin/llama-server, 845\n"
    "GPU-aaa, 5151, /srv/site/.venv/bin/python, 686\n"
    "GPU-bbb, 4242, /usr/local/bin/llama-server, [N/A]\n"
)


def _fake_smi(
    monkeypatch: pytest.MonkeyPatch, gpus: str, apps: str = "", returncode: int = 0
) -> None:
    def run(args: list[str], **_: object) -> CommandResult:
        out = apps if any(a.startswith("--query-compute-apps") for a in args) else gpus
        return CommandResult(tuple(args), returncode, out, "", 1)

    monkeypatch.setattr(gpu_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(gpu_mod, "run_command", run)


def test_each_gpu_comes_with_its_load_and_who_holds_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_smi(monkeypatch, _GPU_CSV, _APPS_CSV)

    gpus = query_gpus()

    assert gpus is not None
    first, second = gpus
    assert (first.index, first.name, first.utilization_pct) == (0, "Tesla V100-PCIE-32GB", 0.0)
    assert (first.memory_used_mib, first.memory_total_mib) == (1535, 32768)
    assert [(p.pid, p.name, p.memory_mib) for p in first.processes] == [
        (4242, "llama-server", 845),
        (5151, "python", 686),
    ]
    assert [(p.name, p.memory_mib) for p in second.processes] == [("llama-server", None)]
    assert busy_gpus(gpus, threshold_pct=10.0) == [1]


def test_a_missing_or_failing_nvidia_smi_means_no_gpu(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu_mod.shutil, "which", lambda name: None)
    assert query_gpus() is None
    assert require_gpus(0) == []
    with pytest.raises(GpuUnavailableError, match="2 GPU"):
        require_gpus(2)

    _fake_smi(monkeypatch, "", returncode=9)
    assert query_gpus() is None


def test_fewer_gpus_than_expected_is_an_error_naming_those_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_smi(monkeypatch, "0, GPU-aaa, Tesla V100-PCIE-32GB, 0, 10, 32768\n")

    with pytest.raises(GpuUnavailableError, match=r"2 GPU\(s\) expected, nvidia-smi lists 1"):
        require_gpus(2)
    assert len(require_gpus(1)) == 1


def test_unsupported_readings_are_none_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_smi(monkeypatch, "0, GPU-aaa, Some GPU, [N/A], [N/A], 4096\n")

    (gpu,) = query_gpus() or []

    assert gpu.utilization_pct is None and gpu.memory_used_mib is None
    assert busy_gpus([gpu], threshold_pct=0.0) == []


def _hold_lock(path: str, held: multiprocessing.synchronize.Event, release_s: float) -> None:
    with gpu_lock(path, wait_s=1, holder="cuda.bench qm_gpu_bench"):
        held.set()
        time.sleep(release_s)


def test_a_second_run_waits_then_names_the_holder(tmp_path: Path) -> None:
    lock = str(tmp_path / "gpu.lock")
    held = multiprocessing.Event()
    other = multiprocessing.Process(target=_hold_lock, args=(lock, held, 5.0))
    other.start()
    try:
        assert held.wait(10)
        started = time.monotonic()
        with (
            pytest.raises(GpuLockTimeoutError, match=r"cuda\.bench qm_gpu_bench"),
            gpu_lock(lock, wait_s=1, holder="cuda.test"),
        ):
            pass
        assert time.monotonic() - started >= 1
    finally:
        other.join(10)


def test_the_lock_is_taken_once_the_holder_is_done(tmp_path: Path) -> None:
    lock = str(tmp_path / "gpu.lock")
    held = multiprocessing.Event()
    other = multiprocessing.Process(target=_hold_lock, args=(lock, held, 0.5))
    other.start()
    try:
        assert held.wait(10)
        with gpu_lock(lock, wait_s=10, holder="cuda.test"):
            assert "cuda.test" in Path(lock).read_text(encoding="utf-8")
        assert Path(lock).read_text(encoding="utf-8") == ""  # released: no stale holder
    finally:
        other.join(10)


def test_no_lock_file_locks_nothing() -> None:
    with gpu_lock(None, wait_s=0, holder="x"), gpu_lock(None, wait_s=0, holder="y"):
        pass
