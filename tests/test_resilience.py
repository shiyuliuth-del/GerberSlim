from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from gerber_compressor.diagnostics import format_error_report
from gerber_compressor.engine import CompressionEngine
from gerber_compressor.geometry import ParsedContour
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options
from gerber_compressor.region import _PATH_CACHE, optimize_contour
from gerber_compressor.resources import ResourceGuard, ResourceSnapshot
from tests.test_engine import write_demo

MiB = 1 << 20
GiB = 1 << 30


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ResourceGuardTests(unittest.TestCase):
    def _guard(self, state, *, clock, sleep, logs, events):
        hw = SimpleNamespace(total_ram_gb=16.0, logical_cpus=8)
        return ResourceGuard(
            hw,
            output_dir=".",
            input_size=100 * MiB,
            log_cb=logs.append,
            status_cb=lambda reason, snap: events.append((reason, snap)),
            sampler=lambda: state["snap"],
            clock=clock,
            sleep=sleep,
            poll_interval=0.25,
            log_interval=0.5,
            cpu_sustain_s=2.0,
        )

    def test_memory_pause_waits_for_release_and_resumes(self):
        state = {
            "snap": ResourceSnapshot(
                available_memory=400 * MiB,
                total_memory=16 * GiB,
                disk_free=10 * GiB,
                external_cpu=5.0,
            )
        }
        logs = []
        events = []
        sleep_calls = []

        def sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 3:
                state["snap"].available_memory = 3 * GiB

        guard = self._guard(
            state, clock=lambda: 0.0, sleep=sleep, logs=logs, events=events
        )
        self.assertTrue(guard.wait_ready())
        self.assertEqual(len(sleep_calls), 3)
        self.assertTrue(any("内存紧张" in line for line in logs))
        self.assertTrue(any("已恢复" in line for line in logs))
        self.assertTrue(any(reason and "内存紧张" in reason for reason, _ in events))

        # Hysteresis: recovery just above the pause floor is not enough.
        guard._mem_paused = False
        state["snap"].available_memory = guard.memory_floor - MiB
        self.assertTrue(guard.check())
        state["snap"].available_memory = guard.memory_floor + MiB
        self.assertTrue(guard.check())
        state["snap"].available_memory = guard.memory_resume + MiB
        self.assertEqual(guard.check(), "")

    def test_cancel_aborts_resource_wait(self):
        state = {
            "snap": ResourceSnapshot(
                available_memory=100 * MiB,
                total_memory=16 * GiB,
                disk_free=10 * GiB,
            )
        }
        cancel = SimpleNamespace(flag=False)
        cancel.is_set = lambda: cancel.flag

        class _CancelEvent:
            def is_set(self):
                return cancel.flag

            def wait(self, seconds):
                cancel.flag = True
                return True

        hw = SimpleNamespace(total_ram_gb=16.0, logical_cpus=8)
        logs = []
        guard = ResourceGuard(
            hw,
            output_dir=".",
            input_size=10 * MiB,
            cancel_event=_CancelEvent(),
            log_cb=logs.append,
            sampler=lambda: state["snap"],
            clock=lambda: 0.0,
            log_interval=0.5,
        )
        self.assertFalse(guard.wait_ready())
        self.assertTrue(any("内存紧张" in line for line in logs))

    def test_external_cpu_contention_pauses_only_when_sustained(self):
        clock = _FakeClock()
        state = {
            "snap": ResourceSnapshot(
                available_memory=8 * GiB,
                total_memory=16 * GiB,
                disk_free=10 * GiB,
                system_cpu=100.0,
                own_cpu=20.0,
                external_cpu=80.0,
            )
        }
        logs = []
        events = []
        calls = [0]

        def sleep(seconds):
            calls[0] += 1
            clock.advance(max(seconds, 0.5))
            if calls[0] >= 2:
                state["snap"].external_cpu = 40.0
                state["snap"].system_cpu = 60.0

        guard = self._guard(
            state, clock=clock, sleep=sleep, logs=logs, events=events
        )
        # External load 80% is below the 92% pause threshold: no pause.
        self.assertEqual(guard.check(), "")
        state["snap"].external_cpu = 95.0
        state["snap"].system_cpu = 100.0
        # The first high sample starts the timer; not paused yet.
        self.assertEqual(guard.check(), "")
        clock.advance(2.1)
        self.assertTrue(guard.wait_ready())
        self.assertGreaterEqual(calls[0], 2)
        self.assertTrue(any("CPU" in line for line in logs))
        self.assertTrue(any("已恢复" in line for line in logs))

    def test_disk_floor_pause_reason(self):
        state = {
            "snap": ResourceSnapshot(
                available_memory=8 * GiB,
                total_memory=16 * GiB,
                disk_free=1 * MiB,
            )
        }
        logs = []
        events = []
        guard = self._guard(
            state,
            clock=lambda: 0.0,
            sleep=lambda seconds: state["snap"].__setattr__("disk_free", 10 * GiB),
            logs=logs,
            events=events,
        )
        self.assertTrue(guard.wait_ready())
        self.assertTrue(any("磁盘空间不足" in line for line in logs))


    def test_wait_memory_ready_requires_resume_margin_even_above_floor(self):
        floor = 100 * MiB
        state = {
            "snap": ResourceSnapshot(
                available_memory=floor + 10 * MiB,
                total_memory=16 * GiB,
                disk_free=10 * GiB,
            )
        }
        calls = []

        def sleep(seconds):
            calls.append(seconds)
            if len(calls) >= 2:
                state["snap"].available_memory = floor * 2

        hw = SimpleNamespace(total_ram_gb=16.0, logical_cpus=8)
        guard = ResourceGuard(
            hw, output_dir=".", input_size=10 * MiB,
            sampler=lambda: state["snap"], sleep=sleep,
            memory_floor_bytes=floor, poll_interval=0.01,
        )
        self.assertTrue(guard.wait_memory_ready())
        self.assertGreaterEqual(len(calls), 2)


class EngineResilienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gerberslim-resilience-")
        self.dir = Path(self.tmp.name)
        self.inp = self.dir / "in.gbr"
        self.out = self.dir / "out.gbr"
        self.hw = detect_hardware()
        write_demo(self.inp, blocks=700, modal_raw=True)
        self.assertGreater(self.inp.stat().st_size, 1_200_000)
        for key in (
            "GERBERSLIM_TEST_WORKER_FAULT",
            "GERBERSLIM_TEST_WORKER_STALL",
            "GERBERSLIM_MAX_RESOURCE_RETRIES",
            "GERBERSLIM_MAX_OTHER_RETRIES",
        ):
            os.environ.pop(key, None)

    def tearDown(self):
        for key in (
            "GERBERSLIM_TEST_WORKER_FAULT",
            "GERBERSLIM_TEST_WORKER_STALL",
            "GERBERSLIM_MAX_RESOURCE_RETRIES",
            "GERBERSLIM_MAX_OTHER_RETRIES",
        ):
            os.environ.pop(key, None)
        self.tmp.cleanup()

    def _run(self, workers=2, logs=None):
        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=workers, chunk_size_mb=1, tolerance_um=0.1),
            self.hw,
            log_cb=(logs.append if logs is not None else None),
        )
        return eng.run()

    def test_memory_pressure_retries_chunk_and_matches_clean_output(self):
        baseline = self._run()
        baseline_bytes = self.out.read_bytes()
        self.out.unlink()
        os.environ["GERBERSLIM_TEST_WORKER_FAULT"] = "1:memory"
        logs = []
        result = self._run(logs=logs)
        self.assertEqual(self.out.read_bytes(), baseline_bytes)
        self.assertEqual(result.warnings, [])
        self.assertTrue(any("第 1 次处理失败" in line and "MemoryError" in line for line in logs))
        self.assertTrue(any("等待系统资源释放后继续重试" in line for line in logs))
        self.assertEqual(result.chunks, baseline.chunks)

    def test_worker_crash_rebuilds_pool_and_matches_clean_output(self):
        baseline = self._run()
        baseline_bytes = self.out.read_bytes()
        self.out.unlink()
        os.environ["GERBERSLIM_TEST_WORKER_FAULT"] = "1:crash"
        logs = []
        result = self._run(logs=logs)
        self.assertEqual(self.out.read_bytes(), baseline_bytes)
        self.assertEqual(result.warnings, [])
        self.assertTrue(any("工作进程池已重建" in line for line in logs))
        self.assertEqual(result.chunks, baseline.chunks)

    def test_persistent_chunk_failure_falls_back_to_raw_chunk(self):
        baseline = self._run()
        baseline_bytes = self.out.read_bytes()
        self.out.unlink()
        os.environ["GERBERSLIM_TEST_WORKER_FAULT"] = "1:memory:always"
        os.environ["GERBERSLIM_MAX_RESOURCE_RETRIES"] = "1"
        logs = []
        result = self._run(workers=1, logs=logs)
        self.assertTrue(self.out.exists())
        self.assertTrue(any("按原样保留" in w for w in result.warnings))
        self.assertIn("原样保留", "\n".join(logs))
        text = self.out.read_bytes().decode("gbk", "replace")
        self.assertTrue(text.rstrip().endswith("M02*"))
        self.assertNotEqual(self.out.read_bytes(), baseline_bytes)

    def test_engine_pauses_on_memory_pressure_and_reports_status(self):
        from unittest import mock
        import gerber_compressor.engine as engine_module

        orig_guard = engine_module.ResourceGuard
        state = {
            "calls": 0,
            "snap": ResourceSnapshot(
                available_memory=100 * MiB,
                total_memory=16 * GiB,
                disk_free=10 * GiB,
            ),
        }

        def sampler():
            state["calls"] += 1
            if state["calls"] >= 5:
                state["snap"].available_memory = 4 * GiB
            return state["snap"]

        def make_guard(*args, **kwargs):
            kwargs["sampler"] = sampler
            kwargs["poll_interval"] = 0.05
            return orig_guard(*args, **kwargs)

        events = []
        logs = []
        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=2, chunk_size_mb=1, tolerance_um=0.1),
            self.hw,
            progress_cb=events.append,
            log_cb=logs.append,
        )
        with mock.patch.object(engine_module, "ResourceGuard", make_guard):
            result = eng.run()
        self.assertTrue(self.out.exists())
        self.assertLess(result.output_size, self.inp.stat().st_size)
        self.assertEqual(result.chunks, 2)
        self.assertTrue(
            any(e.get("stage") == "wait_resources" and "内存紧张" in e.get("reason", "")
                for e in events)
        )
        self.assertTrue(any("等待系统资源释放" in line for line in logs))
        self.assertTrue(any("已恢复" in line for line in logs))

    def test_cancel_terminates_stalled_workers_immediately(self):
        import threading
        import time
        from gerber_compressor.engine import EngineCancelled, _executor_processes

        os.environ["GERBERSLIM_TEST_WORKER_STALL"] = "20"
        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=2, chunk_size_mb=1, tolerance_um=0.1),
            self.hw,
        )
        errors = []
        started = threading.Event()

        def run_engine():
            started.set()
            try:
                eng.run()
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_engine, daemon=True)
        worker.start()
        self.assertTrue(started.wait(2))
        # Wait until at least one worker process is actually alive and stalled.
        deadline = time.monotonic() + 8.0
        saw_worker = False
        while time.monotonic() < deadline:
            ex = eng._executor
            if ex is not None and any(p.is_alive() for p in _executor_processes(ex)):
                saw_worker = True
                break
            time.sleep(0.02)
        self.assertTrue(saw_worker, "worker process did not start")
        begin = time.monotonic()
        eng.cancel()
        worker.join(timeout=3.0)
        elapsed = time.monotonic() - begin
        self.assertFalse(worker.is_alive(), "engine did not stop after cancel")
        self.assertLess(elapsed, 2.0)
        self.assertTrue(errors and isinstance(errors[0], EngineCancelled), errors)
        self.assertFalse(self.out.exists())
        leftovers = list(self.dir.glob(".gerberslim_*"))
        self.assertEqual(leftovers, [])

    def test_pause_before_run_waits_until_resumed(self):
        import threading
        import time

        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=1, chunk_size_mb=1, tolerance_um=0.1),
            self.hw,
        )
        eng.pause()
        errors = []

        def run():
            try:
                eng.run()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(0.25)
        self.assertTrue(thread.is_alive())
        self.assertTrue(eng.is_paused())
        self.assertFalse(self.out.exists())
        eng.resume()
        thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.out.exists())

    def test_cancel_while_paused_stops_immediately(self):
        import threading
        import time
        from gerber_compressor.engine import EngineCancelled

        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=2, chunk_size_mb=1, tolerance_um=0.1),
            self.hw,
        )
        eng.pause()
        errors = []

        def run():
            try:
                eng.run()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        time.sleep(0.2)
        self.assertTrue(thread.is_alive())
        begin = time.monotonic()
        eng.cancel()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - begin, 2.0)
        self.assertTrue(errors and isinstance(errors[0], EngineCancelled))
        self.assertFalse(self.out.exists())

    def test_pause_and_resume_during_worker_execution(self):
        import threading
        import time
        from gerber_compressor.engine import _executor_processes

        os.environ["GERBERSLIM_TEST_WORKER_STALL"] = "0.6"
        eng = CompressionEngine(
            str(self.inp), str(self.out),
            Options(workers=2, chunk_size_mb=1, tolerance_um=0.1),
            self.hw,
        )
        errors = []

        def run():
            try:
                eng.run()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        # Wait for a worker to exist, then pause while it is executing.
        while time.monotonic() < deadline:
            ex = eng._executor
            if ex is not None and any(p.is_alive() for p in _executor_processes(ex)):
                break
            time.sleep(0.01)
        eng.pause()
        time.sleep(0.15)
        self.assertTrue(eng.is_paused())
        self.assertTrue(thread.is_alive())
        eng.resume()
        thread.join(8)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.out.exists())
        self.assertIn("M02*", self.out.read_bytes().decode("gbk", "replace"))

    def test_conversion_failure_report_is_detailed(self):
        bad = self.dir / "bad.gds"
        bad.write_bytes(b"\x00\x06\x00\x02" + b"\x00" * 64)
        eng = CompressionEngine(
            str(bad), str(self.out), Options(workers=1), self.hw
        )
        with self.assertRaises(ValueError):
            eng.run()
        report = format_error_report(
            ValueError("测试错误"),
            input_path=str(bad), output_path=str(self.out),
            stage="GDS/OAS 转换为 Gerber", log_lines=["line1", "line2"],
        )
        self.assertIn("ValueError", report)
        self.assertIn("GDS/OAS 转换为 Gerber", report)
        self.assertIn(str(bad), report)
        self.assertIn("错误堆栈", report)
        self.assertIn("line2", report)


class SpeedCacheTests(unittest.TestCase):
    @staticmethod
    def _rounded_rect(x0=0, y0=0, w=40000, h=10000, r=3000, n=8):
        pts = []
        corners = (
            (x0 + w - r, y0 + r, -math.pi / 2, 0.0),
            (x0 + w - r, y0 + h - r, 0.0, math.pi / 2),
            (x0 + r, y0 + h - r, math.pi / 2, math.pi),
            (x0 + r, y0 + r, math.pi, 3 * math.pi / 2),
        )
        for cx, cy, a0, a1 in corners:
            for i in range(n + 1):
                a = a0 + (a1 - a0) * i / n
                pts.append((round(cx + r * math.cos(a)), round(cy + r * math.sin(a))))
        return pts

    def test_convex_rounded_rect_skips_merged_stroke_and_caches_path(self):
        from gerber_compressor.stroke import _quick_reject_merged_stroke, recover_stroke
        pts0 = self._rounded_rect()
        self.assertTrue(_quick_reject_merged_stroke(pts0))
        self.assertIsNone(recover_stroke(pts0, 100.0))
        _PATH_CACHE.clear()
        opts = Options()
        kind1, shape1 = optimize_contour(ParsedContour(pts0), 100.0, opts)
        self.assertEqual(kind1, "path")
        self.assertGreater(len(_PATH_CACHE), 0)
        dx, dy = 500000, -300000
        pts1 = [(x + dx, y + dy) for x, y in pts0]
        kind2, shape2 = optimize_contour(ParsedContour(pts1), 100.0, opts)
        self.assertEqual(kind2, "path")
        self.assertEqual(
            [(x + dx, y + dy) for x, y in shape1.points], shape2.points
        )
        for a, b in zip(shape1.arcs, shape2.arcs):
            self.assertEqual(a is None, b is None)
            if a is not None:
                self.assertEqual((a.cx + dx, a.cy + dy, a.cw), (b.cx, b.cy, b.cw))
        self.assertEqual(len(shape1.points), len(shape2.points))


if __name__ == "__main__":
    unittest.main()
