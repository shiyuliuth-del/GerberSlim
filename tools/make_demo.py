#!/usr/bin/env python3
"""Generate a synthetic GDS-style Gerber for exercising GerberSlim.

Usage:
  python3 tools/make_demo.py examples/demo.gbr
  python3 tools/make_demo.py /tmp/large.gbr --blocks 20000
"""
from __future__ import annotations

import argparse
import math
import os


def circle(cx, cy, r, n):
    return [(round(cx + r * math.cos(2 * math.pi * i / n)),
             round(cy + r * math.sin(2 * math.pi * i / n))) for i in range(n)]


def capsule(x1, y1, x2, y2, r, n=24):
    out = []
    for i in range(n + 1):
        a = -math.pi / 2 + math.pi * i / n
        out.append((round(x2 + r * math.cos(a)), round(y2 + r * math.sin(a))))
    for i in range(n + 1):
        a = math.pi / 2 + math.pi * i / n
        out.append((round(x1 + r * math.cos(a)), round(y1 + r * math.sin(a))))
    return out


def rounded_rect(xl, yb, xr, yt, r, n=16):
    out = []
    for i in range(n + 1):
        a = -math.pi / 2 + (math.pi / 2) * i / n
        out.append((round(xr - r + r * math.cos(a)), round(yb + r + r * math.sin(a))))
    for i in range(n + 1):
        a = (math.pi / 2) * i / n
        out.append((round(xr - r + r * math.cos(a)), round(yt - r + r * math.sin(a))))
    for i in range(n + 1):
        a = math.pi / 2 + (math.pi / 2) * i / n
        out.append((round(xl + r + r * math.cos(a)), round(yt - r + r * math.sin(a))))
    for i in range(n + 1):
        a = math.pi + (math.pi / 2) * i / n
        out.append((round(xl + r + r * math.cos(a)), round(yb + r + r * math.sin(a))))
    return out


def emit_region(f, pts):
    f.write("G36*\n")
    x, y = pts[0]
    f.write(f"X{x}Y{y}D02*\n")
    for x, y in pts[1:]:
        f.write(f"X{x}Y{y}D01*\n")
    x, y = pts[0]
    f.write(f"X{x}Y{y}D01*\n")
    f.write("G37*\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("output")
    ap.add_argument("--blocks", type=int, default=40,
                    help="number of circle+capsule groups")
    args = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    c = circle(0, 0, 10000, 64)
    with open(args.output, "w", encoding="ascii", buffering=1 << 20) as f:
        f.write("G04 GerberSlim synthetic demo*\n")
        f.write("%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n")
        for k in range(args.blocks):
            cx = (k % 10) * 50000 - 250000
            cy = (k // 10) * 50000 - 250000
            pts = [(x + cx, y + cy) for x, y in c]
            emit_region(f, pts)
            cap = capsule(cx - 12000, cy + 20000, cx + 12000, cy + 20000, 3000)
            emit_region(f, cap)
            if k % 4 == 0:
                emit_region(f, rounded_rect(cx - 20000, cy - 25000,
                                            cx + 20000, cy - 15000, 3000))
        f.write("M02*\n")


if __name__ == "__main__":
    main()
