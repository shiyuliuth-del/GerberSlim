#!/usr/bin/env python3
"""Create a small, safely terminated slice of a pure-D01 Gerber for validation.

Examples:
    python3 tools/make_validation_case.py L2.gbr /tmp/small.gbr --size-mb 10
    python3 tools/make_validation_case.py L2.gbr /tmp/small.gbr --size-mb 10 --offset-mb 360

The output keeps the original header and starts/ends on D02 statement
boundaries, so it is a valid Gerber that can be compressed and rendered quickly.
"""
from __future__ import annotations

import argparse
import os


def _header_end(data: bytes) -> int:
    j = data.find(b"D02*")
    if j < 0:
        return 0
    return data.rfind(b"\n", 0, j) + 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("output")
    ap.add_argument("--size-mb", type=float, default=10.0)
    ap.add_argument("--offset-mb", type=float, default=0.0)
    args = ap.parse_args()

    size = os.path.getsize(args.source)
    limit = max(256 * 1024, int(args.size_mb * 1024 * 1024))
    offset = max(0, int(args.offset_mb * 1024 * 1024))
    with open(args.source, "rb") as f:
        head = f.read(min(size, 64 * 1024))
        hdr_end = _header_end(head)
        if hdr_end <= 0:
            print("cannot locate header/first D02")
            return 2
        header = head[:hdr_end]
        if b"G36" in header:
            print("source contains G36; this helper is intended for pure D01 files")
            return 2
        if offset == 0:
            start = 0
        else:
            f.seek(min(size, offset))
            start = min(size, offset)  # adjusted to a D02 boundary below
        f.seek(start)
        block = f.read(min(size - start, limit + 8 * 1024 * 1024))
        cut = block.find(b"D02*", max(0, limit - 64))
        if cut < 0:
            print("no D02 boundary found after target size")
            return 2
        start_in_block = block.rfind(b"\n", 0, cut) + 1
        body = block[:start_in_block].rstrip(b"\r\n")
    if offset == 0:
        data = body + b"\nM02*\n"
    else:
        data = header.rstrip(b"\r\n") + b"\n" + body + b"\nM02*\n"
    with open(args.output, "wb") as f:
        f.write(data)
    print(f"{args.output}: {len(data)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
