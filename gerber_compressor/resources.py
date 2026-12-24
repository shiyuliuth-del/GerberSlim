from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from typing import Callable, Optional

try:
    import psutil
except Exception:  # pragma: no cover - psutil is a declared dependency
    psutil = None


MiB = 1 << 20
GiB = 1 << 30


@dataclass
class ResourceSnapshot:
    available_memory: int = 0
    total_memory: int = 0
    disk_free: int = 0
    system_cpu: float = 0.0
    own_cpu: float = 0.0
    external_cpu: float = 0.0


class ResourceGuard:
    """Pause scheduling while the operating system is short on resources.

    Compression never fails just because memory, CPU or disk space is
    temporarily scarce.  Instead the dispatcher stops launching new chunks,
    lets in-flight workers finish (which releases their memory), and waits
    with a clear, cancellable status message until the system recovers.

    The guard uses hysteresis: once a resource is considered low it waits for
    a comfortable recovery margin before resuming, avoiding rapid pause/resume
    oscillation.  CPU contention only counts *external* CPU load; the
    compressor's own worker processes are subtracted so a full parallel run
    never pauses itself.
    """

    def __init__(
        self,
        hardware,
        *,
        output_dir: str,
        input_size: int = 0,
        cancel_event=None,
        log_cb: Optional[Callable[[str], None]] = None,
        status_cb: Optional[Callable[[str, ResourceSnapshot], None]] = None,
        sampler: Optional[Callable[[], ResourceSnapshot]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Optional[Callable[[float], None]] = None,
        poll_interval: float = 0.25,
        sample_interval: float = 0.20,
        log_interval: float = 5.0,
        status_interval: float = 1.0,
        memory_floor_bytes: Optional[int] = None,
        disk_floor_bytes: Optional[int] = None,
        cpu_pause_pct: float = 92.0,
        cpu_resume_pct: float = 70.0,
        cpu_sustain_s: float = 3.0,
    ):
        self.hardware = hardware
        self.output_dir = output_dir or "."
        self.input_size = max(0, int(input_size))
        self.cancel_event = cancel_event
        self.log_cb = log_cb or (lambda message: None)
        self.status_cb = status_cb
        self._sampler = sampler
        self._clock = clock
        if sleep is not None:
            self._sleep = sleep
        elif cancel_event is not None:
            self._sleep = lambda seconds: cancel_event.wait(seconds)
        else:
            self._sleep = time.sleep
        self.poll_interval = max(0.02, float(poll_interval))
        self.sample_interval = max(0.02, float(sample_interval))
        self.log_interval = max(0.5, float(log_interval))
        self.status_interval = max(0.1, float(status_interval))

        total_mem = int(max(0.0, float(getattr(hardware, "total_ram_gb", 0.0))) * GiB)
        if self._sampler is None and total_mem <= 0 and psutil is not None:
            try:
                total_mem = int(psutil.virtual_memory().total)
            except Exception:
                total_mem = 0
        if total_mem <= 0:
            total_mem = 8 * GiB
        self.total_memory = total_mem
        # Keep a comfortable floor for the OS, desktop and other programs.
        # Background heavy applications can consume memory in bursts; a very
        # low 256 MB threshold allowed workers to start and then fail with
        # MemoryError while the system still looked "available".  Reserve a
        # larger margin (12-15%) with hysteresis below.
        if memory_floor_bytes is None:
            memory_floor_bytes = max(512 * MiB, min(2 * GiB, int(total_mem * 0.15)))
        # In small containers/older machines total RAM can be below the
        # nominal 512 MB floor.  Clamp the floor to half of RAM so it can
        # actually be reached again and does not pause forever.
        self.memory_floor = int(max(1, min(int(memory_floor_bytes),
                                          max(1, total_mem // 2))))
        self.memory_resume = int(self.memory_floor * 1.4)

        self._disk_floor_custom = disk_floor_bytes is not None
        if disk_floor_bytes is None:
            disk_floor_bytes = max(32 * MiB, min(512 * MiB, self.input_size // 20))
        self.disk_floor = int(disk_floor_bytes)
        self.disk_resume = int(self.disk_floor * 1.5)

        self.cpu_pause_pct = float(cpu_pause_pct)
        self.cpu_resume_pct = float(cpu_resume_pct)
        self.cpu_sustain_s = max(0.0, float(cpu_sustain_s))

        self._mem_paused = False
        self._disk_paused = False
        self._cpu_paused = False
        self._cpu_high_since: Optional[float] = None
        self._snapshot = ResourceSnapshot(
            available_memory=self.total_memory,
            total_memory=self.total_memory,
            disk_free=self._disk_free(),
        )
        self._last_sample_at = -1e18
        self._last_cpu_sample_at = -1e18
        self._last_report_at = -1e18
        self._last_status_at = -1e18
        self._last_reason = ""
        self._last_category = ""
        self._was_paused = False
        self._logged_resume = False
        self._primed_cpu = False
        self._psutil_proc = None
        self._cpu_procs: dict[int, object] = {}
        self._error = ""
        if self._sampler is None and psutil is not None:
            # Prime psutil's CPU counters so the first real sample already
            # reflects this process's usage instead of returning zero.
            try:
                psutil.cpu_percent(interval=None)
                self._sample_own_cpu()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # sampling
    # ------------------------------------------------------------------
    def _disk_free(self) -> int:
        try:
            return int(shutil.disk_usage(self.output_dir).free)
        except OSError:
            return 1 << 60

    def _sample_own_cpu(self) -> float:
        """Sum CPU usage of this process tree, normalized to system percent.

        psutil's Process.cpu_percent keeps its baseline on the Process object,
        so process objects must persist across samples; creating a fresh
        Process every time would always report zero for children.
        """
        if psutil is None:
            return 0.0
        try:
            if self._psutil_proc is None:
                self._psutil_proc = psutil.Process()
                # Prime the baseline; the first cpu_percent() call returns 0.
                self._psutil_proc.cpu_percent(interval=None)
            alive: dict[int, object] = {}
            total = 0.0
            pids = {self._psutil_proc.pid}
            try:
                for child in self._psutil_proc.children(recursive=True):
                    pids.add(child.pid)
            except Exception:
                pass
            for pid in pids:
                proc = self._cpu_procs.get(pid)
                if proc is None:
                    try:
                        proc = self._psutil_proc if pid == self._psutil_proc.pid else psutil.Process(pid)
                        # Newly spawned/recycled workers need one priming
                        # sample; otherwise their 0% first reading looks like
                        # external CPU load and falsely pauses dispatch.
                        proc.cpu_percent(interval=None)
                        alive[pid] = proc
                    except Exception:
                        continue
                    continue
                try:
                    total += float(proc.cpu_percent(interval=None))
                    alive[pid] = proc
                except Exception:
                    continue
            self._cpu_procs = alive
            cpus = max(1, int(getattr(self.hardware, "logical_cpus", 1) or 1))
            return min(100.0, total / cpus)
        except Exception:
            return 0.0

    def _default_sample(self) -> ResourceSnapshot:
        now = self._clock()
        total_mem = self.total_memory
        avail_mem = total_mem
        if psutil is not None:
            try:
                vm = psutil.virtual_memory()
                total_mem = int(vm.total)
                avail_mem = int(vm.available)
            except Exception:
                pass
        system_cpu = self._snapshot.system_cpu
        own_cpu = self._snapshot.own_cpu
        if psutil is not None and now - self._last_cpu_sample_at >= 0.8:
            try:
                system_cpu = float(psutil.cpu_percent(interval=None))
                own_cpu = self._sample_own_cpu()
                self._last_cpu_sample_at = now
                self._primed_cpu = True
            except Exception:
                pass
        external_cpu = max(0.0, system_cpu - own_cpu)
        return ResourceSnapshot(
            available_memory=avail_mem,
            total_memory=total_mem,
            disk_free=self._disk_free(),
            system_cpu=system_cpu,
            own_cpu=own_cpu,
            external_cpu=external_cpu,
        )

    def _refresh(self, force: bool = False) -> ResourceSnapshot:
        now = self._clock()
        if self._sampler is not None:
            self._snapshot = self._sampler()
            self._last_sample_at = now
        elif force or now - self._last_sample_at >= self.sample_interval:
            self._snapshot = self._default_sample()
            self._last_sample_at = now
        return self._snapshot

    # ------------------------------------------------------------------
    # state machine
    # ------------------------------------------------------------------
    @staticmethod
    def _fmt_bytes(n: int) -> str:
        if n >= GiB:
            return f"{n / GiB:.2f} GB"
        if n >= MiB:
            return f"{n / MiB:.1f} MB"
        return f"{n} B"

    def _update_state(self, snap: ResourceSnapshot) -> str:
        reasons: list[str] = []

        # Memory: pause below floor, resume only above floor * 1.4.
        if not self._mem_paused:
            if snap.available_memory < self.memory_floor:
                self._mem_paused = True
        elif snap.available_memory >= self.memory_resume:
            self._mem_paused = False
        if self._mem_paused:
            reasons.append(
                f"内存紧张（可用 {self._fmt_bytes(snap.available_memory)}，"
                f"安全阈值 {self._fmt_bytes(self.memory_floor)}）"
            )

        # Disk: pause when free space would risk filling during temp writes.
        if not self._disk_paused:
            if snap.disk_free < self.disk_floor:
                self._disk_paused = True
        elif snap.disk_free >= self.disk_resume:
            self._disk_paused = False
        if self._disk_paused:
            reasons.append(
                f"磁盘空间不足（剩余 {self._fmt_bytes(snap.disk_free)}，"
                f"安全预留 {self._fmt_bytes(self.disk_floor)}）"
            )

        # CPU: require sustained *external* contention before pausing.
        now = self._clock()
        if self.cpu_sustain_s <= 0:
            if not self._cpu_paused:
                self._cpu_paused = snap.external_cpu >= self.cpu_pause_pct
            elif snap.external_cpu <= self.cpu_resume_pct:
                self._cpu_paused = False
        else:
            if snap.external_cpu >= self.cpu_pause_pct:
                if self._cpu_high_since is None:
                    self._cpu_high_since = now
                if now - self._cpu_high_since >= self.cpu_sustain_s:
                    self._cpu_paused = True
            else:
                self._cpu_high_since = None
                if self._cpu_paused and snap.external_cpu <= self.cpu_resume_pct:
                    self._cpu_paused = False
        if self._cpu_paused:
            reasons.append(
                f"CPU 被其他程序长时间占用（外部占用 {snap.external_cpu:.0f}%）"
            )

        return "；".join(reasons)

    def _status_event(self, reason: str) -> None:
        if self.status_cb is not None:
            try:
                self.status_cb(reason, self._snapshot)
            except Exception:
                pass

    def _log(self, message: str) -> None:
        try:
            self.log_cb(message)
        except Exception:
            pass

    def check(self) -> str:
        """Sample resources and return the active pause reason ('' if ready)."""
        snap = self._refresh()
        reason = self._update_state(snap)
        if reason:
            self._was_paused = True
            self._logged_resume = False
        elif self._was_paused:
            self._was_paused = False
            self._last_reason = ""
            self._last_category = ""
            self._last_report_at = -1e18
            self._last_status_at = -1e18
            if not self._logged_resume:
                self._logged_resume = True
                self._log("系统资源已恢复，继续压缩。")
                self._status_event("")
        return reason

    def set_input_size(self, input_size: int) -> None:
        """Update disk reserve thresholds after GDS/OAS conversion."""
        self.input_size = max(0, int(input_size))
        if not self._disk_floor_custom:
            self.disk_floor = max(32 * MiB, min(512 * MiB, self.input_size // 20))
            self.disk_resume = int(self.disk_floor * 1.5)

    def _reason_category(self) -> str:
        cats = []
        if self._mem_paused:
            cats.append("memory")
        if self._disk_paused:
            cats.append("disk")
        if self._cpu_paused:
            cats.append("cpu")
        return ",".join(cats)

    def report(self, reason: str) -> None:
        """Log/emit the current pause reason with separate UI/log cadence."""
        if not reason:
            return
        now = self._clock()
        category = self._reason_category()
        changed = category != self._last_category
        if changed or now - self._last_report_at >= self.log_interval:
            self._last_report_at = now
            self._last_reason = reason
            self._last_category = category
            self._log(
                f"资源紧张，已暂停派发新任务并等待系统资源释放：{reason}"
            )
        if changed or now - self._last_status_at >= self.status_interval:
            self._last_status_at = now
            self._last_category = category
            self._status_event(reason)

    def wait_ready(self) -> bool:
        """Block until resources recover; returns False if cancelled."""
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return False
            reason = self.check()
            if not reason:
                return True
            self.report(reason)
            self._sleep(self.poll_interval)

    def wait_disk_ready(self, reason: str = "") -> bool:
        """Explicitly wait for disk space after an ENOSPC/EDQUOT error.

        Even when the free-space sample still looks healthy (quota, inode or
        delayed-allocation exhaustion), an explicit error must introduce a
        sleep before retrying; otherwise write/allocation failures spin at
        100% CPU with zero delay.
        """
        from_error = bool(reason)
        if not reason:
            reason = f"磁盘写入空间不足（安全预留 {self._fmt_bytes(self.disk_floor)}）"
        first = True
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return False
            snap = self._refresh(force=True)
            if snap.disk_free >= self.disk_floor and not self._disk_paused:
                if from_error and first:
                    first = False
                    self.report(reason)
                    self._sleep(self.poll_interval)
                    continue
                return self.wait_ready()
            if snap.disk_free < self.disk_floor:
                self._disk_paused = True
            elif snap.disk_free >= self.disk_resume:
                self._disk_paused = False
            self.report(reason)
            first = False
            self._sleep(self.poll_interval)

    def wait_memory_ready(self, min_available_bytes: Optional[int] = None) -> bool:
        """Wait until memory has comfortable headroom after a MemoryError.

        Unlike ``wait_ready`` this always requires the higher resume margin,
        even if a stale/coarse sample previously reported enough free memory.
        """
        target = self.memory_resume
        if min_available_bytes is not None:
            target = max(target, int(min_available_bytes))
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                return False
            snap = self._refresh(force=True)
            if snap.available_memory >= target:
                if not self._mem_paused:
                    return True
                return self.wait_ready()
            self._mem_paused = True
            reason = (
                f"内存紧张（可用 {self._fmt_bytes(snap.available_memory)}，"
                f"安全阈值 {self._fmt_bytes(self.memory_floor)}）"
            )
            self.report(reason)
            self._sleep(self.poll_interval)

    def pause_reason(self) -> str:
        return self.check()

    @property
    def snapshot(self) -> ResourceSnapshot:
        return self._snapshot

    def describe(self) -> str:
        snap = self._snapshot
        return (
            f"可用内存 {self._fmt_bytes(snap.available_memory)}/{self._fmt_bytes(snap.total_memory)}"
            f" · 磁盘剩余 {self._fmt_bytes(snap.disk_free)}"
            f" · 外部 CPU {snap.external_cpu:.0f}%"
        )
