from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from typing import Any, Optional

# concurrent.futures.ProcessPoolExecutor on Windows rejects max_workers > 61.
# Cap auto and explicit values on every platform so a saved/config choice can
# never crash the Windows GUI.
MAX_WORKERS = 61

try:
    import psutil
except Exception:  # pragma: no cover - psutil is a declared dependency
    psutil = None


def _parse_positive_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value >= 1.0 and value.is_integer():
            return int(value)
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        iv = int(text, 10)
        return iv if iv > 0 else None
    except ValueError:
        try:
            fv = float(text)
        except ValueError:
            return None
        if math.isfinite(fv) and fv >= 1.0 and fv.is_integer():
            return int(fv)
        return None


def _parse_positive_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fv = float(value)
        return fv if math.isfinite(fv) and fv > 0.0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        fv = float(text)
    except ValueError:
        return None
    return fv if math.isfinite(fv) and fv > 0.0 else None


def env_worker_limit() -> Optional[int]:
    """Read DieShiftWorkbench CPU concurrency cap from ``PLP_WF_WORKERS``."""
    raw = os.environ.get("PLP_WF_WORKERS")
    val = _parse_positive_int(raw)
    if val is None:
        return None
    return max(1, min(val, MAX_WORKERS))


def env_memory_limit_gb() -> Optional[float]:
    """Read DieShiftWorkbench memory cap (GB) from ``PLP_WF_MEMORY_LIMIT_GB``."""
    gb = _parse_positive_float(os.environ.get("PLP_WF_MEMORY_LIMIT_GB"))
    mb = _parse_positive_float(os.environ.get("PLP_WF_MEMORY_LIMIT_MB"))
    caps: list[float] = []
    if gb is not None:
        caps.append(gb)
    if mb is not None:
        caps.append(mb / 1024.0)
    return min(caps) if caps else None


def _first_present(mapping: dict, names: tuple[str, ...]) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def startup_json_quotas(
    config_path: Optional[str] = None,
) -> tuple[Optional[int], Optional[float]]:
    """Read optional ``workers`` and ``memory_mb``/``memory_limit_gb`` caps from startup JSON.

    Returns ``(worker_cap, memory_cap_gb)``.  Missing or unreadable JSON files
    yield ``(None, None)`` without raising.
    """
    candidate = config_path
    if not candidate:
        for env_name in ("PLP_WF_STARTUP_CONFIG", "GERBERSLIM_CONFIG_PATH"):
            raw = os.environ.get(env_name, "").strip()
            if raw:
                expanded = os.path.abspath(os.path.expanduser(os.path.expandvars(raw)))
                if os.path.isfile(expanded):
                    candidate = expanded
                    break
    if not candidate:
        try:
            from .autoconfig import find_startup_config, software_config_dir
            candidate = find_startup_config(software_config_dir())
        except Exception:
            candidate = None
    if not candidate or not os.path.isfile(candidate):
        return None, None
    try:
        with open(candidate, "r", encoding="utf-8-sig") as fp:
            raw = json.load(fp)
    except Exception:
        return None, None
    if not isinstance(raw, dict):
        return None, None

    source = dict(raw)
    nested = raw.get("options", raw.get("选项"))
    if isinstance(nested, dict):
        merged = dict(nested)
        for k, v in raw.items():
            if k not in ("options", "选项"):
                merged[k] = v
        source = merged

    workers_raw = _first_present(
        source, ("workers", "processes", "jobs", "并行进程", "进程数")
    )
    worker_cap = _parse_positive_int(workers_raw)
    if worker_cap is not None:
        worker_cap = max(1, min(worker_cap, MAX_WORKERS))

    mem_caps: list[float] = []
    mem_mb_raw = _first_present(
        source, ("memory_mb", "memory_limit_mb", "max_memory_mb", "内存MB")
    )
    mem_mb = _parse_positive_float(mem_mb_raw)
    if mem_mb is not None:
        mem_caps.append(mem_mb / 1024.0)
    mem_gb_raw = _first_present(
        source, ("memory_limit_gb", "memory_gb", "memory", "内存", "内存预算")
    )
    mem_gb = _parse_positive_float(mem_gb_raw)
    if mem_gb is not None:
        mem_caps.append(mem_gb)

    return worker_cap, (min(mem_caps) if mem_caps else None)


def resolve_quota_limits(
    config_path: Optional[str] = None,
    *,
    worker_limit: Optional[int] = None,
    memory_limit_gb: Optional[float] = None,
) -> tuple[Optional[int], Optional[float]]:
    """Combine env, startup JSON, and explicit hard upper bounds (strictest wins)."""
    w_caps: list[int] = []
    m_caps: list[float] = []

    env_w = env_worker_limit()
    if env_w is not None:
        w_caps.append(env_w)
    env_m = env_memory_limit_gb()
    if env_m is not None:
        m_caps.append(env_m)

    json_w, json_m = startup_json_quotas(config_path)
    if json_w is not None:
        w_caps.append(json_w)
    if json_m is not None:
        m_caps.append(json_m)

    arg_w = _parse_positive_int(worker_limit)
    if arg_w is not None:
        w_caps.append(max(1, min(arg_w, MAX_WORKERS)))
    arg_m = _parse_positive_float(memory_limit_gb)
    if arg_m is not None:
        m_caps.append(arg_m)

    return (min(w_caps) if w_caps else None), (min(m_caps) if m_caps else None)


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
    worker_limit: Optional[int] = None
    memory_limit_cap_gb: Optional[float] = None

    def summary(self) -> str:
        quota_parts: list[str] = []
        if self.worker_limit is not None:
            quota_parts.append(f"配额上限 {self.worker_limit} 进程")
        if self.memory_limit_cap_gb is not None:
            quota_parts.append(f"内存上限 {self.memory_limit_cap_gb:.2f} GB")
        suffix = f"（{'，'.join(quota_parts)}）" if quota_parts else ""
        return (
            f"{self.physical_cpus} 物理核 / {self.logical_cpus} 线程 · "
            f"可用内存 {self.available_ram_gb:.1f} GB · "
            f"自动并行 {self.workers} 进程{suffix}"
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


def detect_hardware(
    reserve: bool = True,
    *,
    config_path: Optional[str] = None,
    worker_limit: Optional[int] = None,
    memory_limit_gb: Optional[float] = None,
) -> HardwareProfile:
    logical, physical, affinity = _cpu_counts()
    usable_cpus = max(1, min(logical, affinity))

    cap_workers, cap_mem_gb = resolve_quota_limits(
        config_path,
        worker_limit=worker_limit,
        memory_limit_gb=memory_limit_gb,
    )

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

    # Respect DieShiftWorkbench / startup JSON memory hard cap.
    if cap_mem_gb is not None:
        budget_gb = min(budget_gb, cap_mem_gb)
        budget_gb = max(min(0.05, cap_mem_gb), budget_gb)

    # Pure-Python geometry scales with physical cores. On SMT machines the
    # extra logical CPUs still help I/O and the writer, so use them unless
    # memory or workbench quota restricts concurrency.
    workers = usable_cpus
    per_worker_gb = max(0.35, budget_gb / max(1, workers))
    if per_worker_gb < 0.55:
        workers = max(1, int(budget_gb / 0.55))
    if cap_workers is not None:
        workers = min(workers, cap_workers)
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
        worker_limit=cap_workers,
        memory_limit_cap_gb=cap_mem_gb,
    )


def effective_options(options, hw: HardwareProfile | None = None):
    """Return a copy of Options with workers/chunk/memory filled in and capped."""
    from dataclasses import replace

    hw = hw or detect_hardware()

    # Combine hard upper bounds from live environment variables and hw quotas.
    w_caps = [c for c in (env_worker_limit(), hw.worker_limit) if c is not None and c > 0]
    m_caps = [c for c in (env_memory_limit_gb(), hw.memory_limit_cap_gb) if c is not None and c > 0]
    hard_workers = min(w_caps) if w_caps else None
    hard_mem_gb = min(m_caps) if m_caps else None

    memory_gb = float(options.memory_limit_gb) if options.memory_limit_gb else hw.memory_budget_gb
    memory_gb = min(memory_gb, hw.total_ram_gb)
    if hard_mem_gb is not None:
        memory_gb = min(memory_gb, hard_mem_gb)
        min_floor = min(0.35, hard_mem_gb)
    elif options.memory_limit_gb:
        min_floor = min(0.35, float(options.memory_limit_gb))
    else:
        min_floor = 0.35
    memory_gb = max(max(0.05, min_floor) if min_floor > 0.05 else min_floor, memory_gb)
    memory_rounded = round(memory_gb, 3)
    if hard_mem_gb is not None and memory_rounded > hard_mem_gb:
        memory_rounded = hard_mem_gb

    workers = int(options.workers) if options.workers else hw.workers
    workers = max(1, min(workers, os.cpu_count() or 1, MAX_WORKERS))
    if not options.workers and (hard_mem_gb is not None or options.memory_limit_gb):
        if memory_gb / max(1, workers) < 0.55:
            workers = max(1, min(workers, int(memory_gb / 0.55)))
    if hard_workers is not None:
        workers = max(1, min(workers, hard_workers))

    if options.chunk_size_mb:
        chunk_mb = max(1, min(int(options.chunk_size_mb), 512))
    else:
        # More workers => smaller chunks to bound aggregate memory. Huge
        # files still benefit from enough chunks to keep every worker busy.
        chunk_mb = int((memory_gb * 1024 * 0.30) / (workers * 1.6))
        chunk_mb = max(1, min(chunk_mb, 8))

    max_pending = max(4, min(workers * 4, 64))
    return replace(
        options,
        workers=workers,
        memory_limit_gb=memory_rounded,
        chunk_size_mb=chunk_mb,
    ), max_pending
