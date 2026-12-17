from __future__ import annotations

import os
from dataclasses import dataclass

# concurrent.futures.ProcessPoolExecutor on Windows rejects max_workers > 61.
# Cap auto and explicit values on every platform so a saved/config choice can
# never crash the Windows GUI.
MAX_WORKERS = 61

try:
    import psutil
except Exception:  # pragma: no cover - psutil is a declared dependency
    psutil = None


@dataclass
class HardwareProfile:
    logical_cpus: int
    physical_cpus: int
    affinity_cpus: int
    total_ram_gb: float
    available_ram_gb: float
    workers: int
    memory_budget_gb: float
    chunk_size_mb: int
    max_pending: int

    def summary(self) -> str:
        return (
            f"{self.physical_cpus} 物理核 / {self.logical_cpus} 线程 · "
            f"可用内存 {self.available_ram_gb:.1f} GB · "
            f"自动并行 {self.workers} 进程"
        )


def _cpu_counts() -> tuple[int, int, int]:
    logical = os.cpu_count() or 1
    physical = logical
    affinity = logical
    if psutil is not None:
        try:
            physical = psutil.cpu_count(logical=False) or logical
        except Exception:
            physical = logical
        try:
            affinity = len(psutil.Process().cpu_affinity())
        except Exception:
            affinity = logical
    return logical, physical, affinity


def detect_hardware(reserve: bool = True) -> HardwareProfile:
    logical, physical, affinity = _cpu_counts()
    usable_cpus = max(1, min(logical, affinity))

    total_gb = available_gb = 0.0
    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            total_gb = vm.total / (1024 ** 3)
            available_gb = vm.available / (1024 ** 3)
        except Exception:
            pass
    if total_gb <= 0:
        # Conservative fallback when psutil cannot query the OS.
        total_gb = available_gb = 8.0

    # Leave a floor for the OS/UI, but allow compression to use the rest.
    reserve_gb = max(1.0, min(4.0, total_gb * 0.12)) if reserve else 0.5
    budget_gb = max(0.75, available_gb - reserve_gb)
    budget_gb = min(budget_gb, max(0.75, total_gb - reserve_gb))

    # Pure-Python geometry scales with physical cores. On SMT machines the
    # extra logical CPUs still help I/O and the writer, so use them unless
    # memory is tight.
    workers = usable_cpus
    per_worker_gb = max(0.35, budget_gb / max(1, workers))
    if per_worker_gb < 0.55:
        workers = max(1, int(budget_gb / 0.55))
    workers = max(1, min(workers, MAX_WORKERS))

    # Each in-flight chunk is read/parsed by one worker. Keep total raw chunk
    # buffering comfortably inside the memory budget.
    target_total_chunk_gb = max(0.05, budget_gb * 0.35)
    chunk_mb = int((target_total_chunk_gb * 1024) / (workers * 1.7))
    # More, smaller chunks keep all workers busy on 100 MB–2 GB files.  A
    # single huge region is still handled as one streaming job.
    chunk_mb = max(2, min(chunk_mb, 16))
    max_pending = max(4, min(workers * 4, 64))

    return HardwareProfile(
        logical_cpus=logical,
        physical_cpus=physical,
        affinity_cpus=affinity,
        total_ram_gb=total_gb,
        available_ram_gb=available_gb,
        workers=workers,
        memory_budget_gb=budget_gb,
        chunk_size_mb=chunk_mb,
        max_pending=max_pending,
    )


def effective_options(options, hw: HardwareProfile | None = None):
    """Return a copy of Options with workers/chunk/memory filled in."""
    from dataclasses import replace

    hw = hw or detect_hardware()
    workers = int(options.workers) if options.workers else hw.workers
    workers = max(1, min(workers, os.cpu_count() or 1, MAX_WORKERS))

    memory_gb = float(options.memory_limit_gb) if options.memory_limit_gb else hw.memory_budget_gb
    memory_gb = max(0.35, min(memory_gb, hw.total_ram_gb))

    if options.chunk_size_mb:
        chunk_mb = max(1, min(int(options.chunk_size_mb), 512))
    else:
        # More workers => smaller chunks to bound aggregate memory. Huge
        # files still benefit from enough chunks to keep every worker busy.
        chunk_mb = int((memory_gb * 1024 * 0.30) / (workers * 1.6))
        chunk_mb = max(4, min(chunk_mb, 8))

    max_pending = max(4, min(workers * 4, 64))
    return replace(
        options,
        workers=workers,
        memory_limit_gb=round(memory_gb, 2),
        chunk_size_mb=chunk_mb,
    ), max_pending
