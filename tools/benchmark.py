#!/usr/bin/env python3
"""Benchmark GerberSlim on a file and print resource usage."""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("-o", "--output", default="/tmp/gerberslim_bench_out.gbr")
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--chunk-mb", type=int, default=0)
    ap.add_argument("--tolerance-um", type=float, default=0.1)
    ap.add_argument("--compat", action="store_true")
    args = ap.parse_args()

    hw = detect_hardware()
    print(hw.summary())
    last = [0.0]
    start = time.monotonic()

    def progress(e):
        now = time.monotonic()
        if e.get("stage") == "compress" and now - last[0] > 1.0:
            last[0] = now
            done = e.get("input_done", 0)
            total = e.get("total_input", 1)
            print(f"{100*done/total:6.2f}%  {done/1e6:9.1f} MB  "
                  f"{e.get('speed_mb_s', 0):6.1f} MB/s  chunks={e.get('chunks_done')}")

    eng = CompressionEngine(
        args.input, args.output,
        Options(tolerance_um=args.tolerance_um, workers=args.workers,
                chunk_size_mb=args.chunk_mb, fast_mode=not args.compat),
        hw, progress_cb=progress, log_cb=print,
    )
    r = eng.run()
    print("\nRESULT")
    print(f"  input       {r.input_size/1e6:.2f} MB")
    print(f"  output      {r.output_size/1e6:.2f} MB")
    print(f"  ratio       {r.ratio*100:.2f}%")
    print(f"  time        {r.elapsed_s:.2f} s")
    print(f"  speed       {r.speed_mb_s:.2f} MB/s")
    print(f"  chunks      {r.chunks}  workers={r.workers}")
    print(f"  stats       {r.stats}")
    if r.warnings:
        print("  warnings:")
        for w in r.warnings[:10]:
            print("   ", w)


if __name__ == "__main__":
    main()
