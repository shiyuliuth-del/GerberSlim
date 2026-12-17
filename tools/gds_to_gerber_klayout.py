#!/usr/bin/env python3
"""Stream a GDS cell layer to a Gerber region file using KLayout.

This is the memory-safe converter for very deep/hierarchical GDS files (such as
CoPoS), where gdstk's flatten() can consume excessive RAM.

Run with the Python that has the KLayout module (or via `klayout -b -r`):
  python3 tools/gds_to_gerber_klayout.py design.gds out.gbr --layer 6
  klayout -b -rd input=... -rd output=... -rd layer=6 -r this.py
"""
from __future__ import annotations

import argparse
import os
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("gds")
    ap.add_argument("output")
    ap.add_argument("--layer", type=int, default=-1,
                    help="GDS layer number; default: layer with most shapes")
    ap.add_argument("--datatype", type=int, default=0)
    ap.add_argument("--scale", type=float, default=1.0,
                    help="KLayout dbu units -> Gerber 1nm units (default 1)")
    args = ap.parse_args()

    try:
        import pya
    except Exception:
        print("KLayout Python module (pya) is required", file=sys.stderr)
        return 2

    ly = pya.Layout()
    ly.read(args.gds)
    tops = ly.top_cells()
    if not tops:
        print("no top cell", file=sys.stderr)
        return 2
    top = max(tops, key=lambda c: c.bbox().area() if not c.bbox().empty() else 0)

    # Pick the layer with the largest number of shapes in the cell tree.
    chosen = None
    if args.layer >= 0:
        chosen = ly.layer(args.layer, args.datatype)
    else:
        best = -1
        for li in ly.layer_indexes():
            info = ly.get_info(li)
            n = 0
            for cell in ly.each_cell():
                n += cell.shapes(li).size()
            if n > best:
                best = n
                chosen = li
    if chosen is None or chosen < 0:
        print("no polygon layer found", file=sys.stderr)
        return 2
    info = ly.get_info(chosen)
    scale = args.scale * (ly.dbu / 0.001)  # dbu is um; target nm

    os.makedirs(os.path.dirname(os.path.abspath(args.output)) or ".", exist_ok=True)
    count = 0
    with open(args.output, "w", encoding="ascii", buffering=1 << 20) as f:
        f.write(f"G04 GDS layer {info.layer}/{info.datatype}*\n")
        f.write("%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n")
        it = top.begin_shapes_rec(chosen)
        while not it.at_end():
            shape = it.shape()
            if shape.is_box():
                box = shape.box.transformed(it.itrans())
                pts = [
                    (box.p1.x, box.p1.y), (box.p2.x, box.p1.y),
                    (box.p2.x, box.p2.y), (box.p1.x, box.p2.y),
                ]
            elif shape.is_polygon():
                poly = shape.polygon.transformed(it.itrans())
                pts = [(p.x, p.y) for p in poly.each_point_hull()]
            elif shape.is_path():
                path = shape.path.transformed(it.itrans())
                # KLayout Path#polygon returns the stroked outline.
                poly = path.polygon()
                pts = [(p.x, p.y) for p in poly.each_point_hull()]
            else:
                it.next()
                continue
            if len(pts) < 3:
                it.next()
                continue
            ints = [(round(x * scale), round(y * scale)) for x, y in pts]
            f.write("G36*\n")
            x, y = ints[0]
            f.write(f"X{x}Y{y}D02*\n")
            for x, y in ints[1:]:
                f.write(f"X{x}Y{y}D01*\n")
            x, y = ints[0]
            f.write(f"X{x}Y{y}D01*\nG37*\n")
            count += 1
            it.next()
        f.write("M02*\n")
    print(f"{args.output}: layer {info.layer}/{info.datatype}, {count} polygons, "
          f"{os.path.getsize(args.output)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
