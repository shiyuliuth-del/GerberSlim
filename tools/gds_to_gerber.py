#!/usr/bin/env python3
"""Convert GDSII polygons to simple RS-274X region Gerbers for testing.

This is intentionally a reference converter: every GDS polygon becomes one
G36/G37 region.  It mirrors the common "GDS -> polygonal Gerber" situation that
GerberSlim is designed to compress.  It is not a replacement for a full CAM
GDS exporter (no text, hierarchy semantics, attributes or path reconstruction).

Usage:
  python3 tools/gds_to_gerber.py design.gds out_dir
  python3 tools/gds_to_gerber.py design.gds out_dir --layers 3,7,9
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict

import gdstk


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("gds")
    ap.add_argument("out_dir")
    ap.add_argument("--layers", default="",
                    help="comma separated GDS layer numbers; default all")
    ap.add_argument("--top", default="",
                    help="top cell name; default automatically chooses a non-CONTEXT top")
    ap.add_argument("--scale", type=float, default=0.0,
                    help="user units -> nm; default uses GDS unit")
    args = ap.parse_args()

    lib = gdstk.read_gds(args.gds)
    tops = lib.top_level()
    if not tops:
        print("no top cell")
        return 2
    if args.top:
        cell = next((c for c in lib.cells if c.name == args.top), None)
    else:
        real_tops = [c for c in tops if not c.name.startswith("$$$")]
        cell = max(real_tops or tops, key=lambda c: len(c.polygons) + len(c.references))
    if cell is None:
        print(f"top cell not found: {args.top}")
        return 2
    print(f"top cell: {cell.name}")
    # Flatten references so the exported layer is the full top-level geometry.
    # For very deep GDS hierarchies, use gds_to_gerber_klayout.py instead.
    try:
        cell.flatten()
    except Exception as exc:
        print(f"flatten failed: {exc}; use gds_to_gerber_klayout.py", file=sys.stderr)
        return 2
    scale = args.scale if args.scale > 0 else lib.unit / 1e-9  # 1nm units
    wanted = {int(x) for x in args.layers.split(",") if x.strip()} if args.layers else None
    by_layer: dict[tuple[int, int], list] = defaultdict(list)
    for p in cell.polygons:
        if wanted is None or p.layer in wanted:
            by_layer[(p.layer, p.datatype)].append(p)

    os.makedirs(args.out_dir, exist_ok=True)
    for (layer, datatype), polys in sorted(by_layer.items()):
        suffix = f"L{layer}" + (f"D{datatype}" if datatype else "")
        out = os.path.join(args.out_dir, suffix + ".gbr")
        with open(out, "w", encoding="ascii", buffering=1 << 20) as f:
            f.write(f"G04 GDS layer {layer}/{datatype}*\n")
            f.write("%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n")
            count = 0
            for p in polys:
                pts = [(round(x * scale), round(y * scale)) for x, y in p.points]
                if len(pts) < 3:
                    continue
                if pts[-1] == pts[0]:
                    pts = pts[:-1]
                # GDS polygons can be clockwise; Gerber region fill accepts
                # either ring order.
                f.write("G36*\n")
                x, y = pts[0]
                f.write(f"X{x}Y{y}D02*\n")
                for x, y in pts[1:]:
                    f.write(f"X{x}Y{y}D01*\n")
                x, y = pts[0]
                f.write(f"X{x}Y{y}D01*\nG37*\n")
                count += 1
            f.write("M02*\n")
        print(f"{out}: {count} polygons, {os.path.getsize(out)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
