from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from gerber_compressor.engine import CompressionEngine
from gerber_compressor.hardware import detect_hardware
from gerber_compressor.model import Options
from gerber_compressor.target_format import validate_custom_rs274x

try:
    import gdstk
except Exception:  # pragma: no cover - optional dependency
    gdstk = None


def _sections(text: str):
    order: list[str] = []
    sections: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("%LN") and line.endswith("*%"):
            current = line[3:-2]
            order.append(current)
            sections[current] = []
        elif current is not None and line != "M02*":
            sections[current].append(line)
    return order, sections


def _macros(text: str):
    macros = []
    current = None
    for line in text.splitlines():
        if line.startswith("%AM"):
            current = [line, 0]
        elif current is not None and line == "%":
            macros.append(tuple(current))
            current = None
        elif current is not None and line.startswith("4,"):
            current[1] += 1
    return macros


def _flash_count(lines) -> int:
    return sum(1 for line in lines if line.endswith("D03*"))


def _region_count(lines) -> int:
    return sum(1 for line in lines if line == "G36*")


@unittest.skipIf(gdstk is None, "gdstk not installed")
class PackageCompoundMacroV24Tests(unittest.TestCase):
    def _run(self, inp: Path, out: Path, **option_overrides):
        opts = dict(
            workers=1,
            chunk_size_mb=1,
            tolerance_um=0.5,
            output_format="custom",
            gds_layers="1",
            package_safe=True,
        )
        opts.update(option_overrides)
        CompressionEngine(
            str(inp), str(out), Options(**opts), detect_hardware()
        ).run()
        validate_custom_rs274x(str(out))
        return out.read_bytes().decode("gbk")

    def test_three_package_instances_emit_one_compound_flash_each(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "packages.gds"
            out = d / "packages.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            pkg.add(gdstk.Polygon(
                [(60, 10), (90, 10), (90, 30), (75, 50), (60, 30)],
                layer=1, datatype=0,
            ))
            circle = [
                (30 + 10 * math.cos(i * 2 * math.pi / 64),
                 60 + 10 * math.sin(i * 2 * math.pi / 64))
                for i in range(64)
            ]
            pkg.add(gdstk.Polygon(circle, layer=1, datatype=0))
            pkg.add(gdstk.rectangle((80, 45), (110, 70), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("G36*"), 0)
            macros = _macros(text)
            self.assertEqual(len(macros), 1)
            self.assertEqual(macros[0][1], 5)
            self.assertIn("X0Y0D03*", text)
            self.assertIn("X100000Y0D03*", text)
            self.assertIn("X200000Y0D03*", text)

    def test_distinct_cell_names_with_identical_geometry_reuse_one_macro(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "same.gds"
            out = d / "same.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            a = gdstk.Cell("Package_000001")
            b = gdstk.Cell("Package_000002")
            for cell in (a, b):
                cell.add(gdstk.rectangle((0, 0), (100, 50), layer=1, datatype=0))
                cell.add(gdstk.rectangle((20, 10), (40, 30), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(a, origin=(i * 1000, 0)))
            for i in range(3):
                top.add(gdstk.Reference(b, origin=(i * 1000, 1000)))
            lib.add(a, b, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 6)
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("G36*"), 0)

    def test_equal_member_shapes_at_different_offsets_stay_in_one_package(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "offsets.gds"
            out = d / "offsets.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (40, 30), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((500, 0), (540, 30), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((0, 500), (40, 530), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 3)
            macros = _macros(text)
            self.assertEqual(len(macros), 1)
            self.assertEqual(macros[0][1], 3)
            # The three equal rectangles are separate Primitive-4 contours,
            # not three independent flashes inside one package.
            self.assertEqual(text.count("G54D"), 1)

    def test_nested_shared_cell_and_package_children_stay_in_one_flash(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "nested.gds"
            out = d / "nested.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pad = gdstk.Cell("G_PAD")
            pad.add(gdstk.rectangle((0, 0), (20, 20), layer=1, datatype=0))
            sub = gdstk.Cell("Package_000001_L1")
            sub.add(gdstk.Reference(pad, origin=(0, 0)))
            sub.add(gdstk.Reference(pad, origin=(100, 0)))
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (140, 80), layer=1, datatype=0))
            pkg.add(gdstk.Reference(sub, origin=(0, 0)))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pad, sub, pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 3)
            macros = _macros(text)
            self.assertEqual(len(macros), 1)
            self.assertEqual(macros[0][1], 3)

    def test_rotated_mirrored_and_repeated_packages_get_one_flash_each(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "transforms.gds"
            out = d / "transforms.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            ref = gdstk.Reference(pkg, origin=(0, 0))
            ref.repetition = gdstk.Repetition(
                offsets=[(1000, 0), (2000, 0)]
            )
            top.add(ref)
            top.add(gdstk.Reference(
                pkg, origin=(0, 2000), rotation=math.radians(0.05),
                x_reflection=True,
            ))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            # Base + two repetitions share one macro (3 reuses).  The unique
            # rotated/mirrored instance stays an optimized whole-package G36.
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("G36*"), 2)


    def test_macro_flash_geometry_matches_flattened_packages(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "geometry.gds"
            out = d / "geometry.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.Polygon(
                [(20, 20), (90, 20), (70, 70), (30, 50)],
                layer=1, datatype=0,
            ))
            pkg.add(gdstk.Polygon(
                [(10.5, 10.25), (40.75, 10.25), (40.75, 30.5), (10.5, 30.5)],
                layer=1, datatype=0,
            ))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)

            macros: dict[str, list[list[tuple[float, float]]]] = {}
            current = None
            current_name = None
            for line in text.splitlines():
                if line.startswith("%AM"):
                    current_name = line[3:-1]
                    current = []
                    macros[current_name] = current
                elif current is not None and line == "%":
                    current = None
                    current_name = None
                elif current is not None and line.startswith("4,"):
                    fields = line.split(",")
                    count = int(fields[2])
                    nums = [float(x) for x in fields[3:-1]]
                    current.append([
                        (nums[2 * i], nums[2 * i + 1])
                        for i in range(count + 1)
                    ])

            flashes: list[tuple[str, int, int]] = []
            current_d = None
            for line in text.splitlines():
                if line.startswith("%ADD") and "MACRO" in line:
                    pass
                if line.startswith("G54D"):
                    current_d = int(line[4:-1])
                elif line.endswith("D03*") and current_d is not None:
                    x, y = line[1:-4].split("Y")
                    flashes.append(
                        (macros[f"MACRO{current_d}"], int(x), int(y))
                    )

            def canon(pts):
                pts = [(round(x, 5), round(y, 5)) for x, y in pts]
                n = len(pts)
                if n > 1 and pts[0] == pts[-1]:
                    pts.pop()
                    n -= 1
                variants = []
                for seq in (pts, list(reversed(pts))):
                    k = min(range(n), key=lambda i: seq[i])
                    variants.append(tuple(seq[k:] + seq[:k]))
                return min(variants)

            actual = []
            for prims, fx, fy in flashes:
                ox = fx * 1e-5
                oy = fy * 1e-5
                for prim in prims:
                    actual.append(canon([
                        (ox + x, oy + y) for x, y in prim
                    ]))

            expected = []
            unit_mm = 1e-3
            for ref in top.references:
                for poly in ref.get_polygons(apply_repetitions=True):
                    pts = [(float(x) * unit_mm, float(y) * unit_mm)
                           for x, y in poly.points]
                    expected.append(canon(pts))

            self.assertEqual(sorted(actual), sorted(expected))


    def test_oas_package_hierarchy_uses_same_compound_macro(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "packages.oas"
            out = d / "packages.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_oas(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("G36*"), 0)


    def test_package_with_stroked_path_stays_in_one_flash(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "path_pkg.gds"
            out = d / "path_pkg.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.FlexPath(
                [(20, 20), (100, 20), (100, 70)],
                10, layer=1, datatype=0,
            ))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("G36*"), 0)
            macros = _macros(text)
            self.assertGreaterEqual(macros[0][1], 2)


    def test_unique_packages_stay_whole_g36_instead_of_bloating_macros(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "unique.gds"
            out = d / "unique.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            a = gdstk.Cell("Package_000001")
            a.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            a.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            b = gdstk.Cell("Package_000002")
            b.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            b.add(gdstk.rectangle((60, 20), (90, 50), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            top.add(gdstk.Reference(a, origin=(0, 0)))
            top.add(gdstk.Reference(b, origin=(1000, 0)))
            lib.add(a, b, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 0)
            self.assertEqual(text.count("%AMMACRO"), 0)
            self.assertEqual(text.count("G36*"), 4)
            self.assertNotIn("GERBERSLIM", text)


    def test_unique_package_g36_still_uses_arc_fitting(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "arcfit.gds"
            out = d / "arcfit.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            circle = [
                (60 + 30 * math.cos(i * 2 * math.pi / 64),
                 40 + 30 * math.sin(i * 2 * math.pi / 64))
                for i in range(64)
            ]
            pkg.add(gdstk.Polygon(circle, layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            top.add(gdstk.Reference(pkg, origin=(0, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 0)
            self.assertEqual(text.count("%AMMACRO"), 0)
            self.assertEqual(text.count("G36*"), 1)
            self.assertRegex(text, r"G0[23]")


    def test_same_cell_subgrid_origins_reuse_one_macro(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "jitter.gds"
            out = d / "jitter.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for ox in (0.0, 1.004, 2.006):
                top.add(gdstk.Reference(pkg, origin=(ox, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("G36*"), 0)

    def test_mixed_hierarchy_and_flattened_geometry_gets_global_protection(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "mixed.gds"
            out = d / "mixed.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            top.add(gdstk.rectangle((0, 2000), (300, 2100), layer=127, datatype=0))
            top.add(gdstk.rectangle((10, 2010), (100, 2050), layer=1, datatype=0))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            # Compound package flashes survive alongside the protected flat
            # geometry; the direct polygon is not macroized/flashed.
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("G36*"), 1)
            self.assertNotIn("GERBERSLIM", text)

    def test_recompressing_converted_gerber_keeps_whole_package_g36(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "unique.gds"
            first = d / "first.gbr"
            second = d / "second.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            top.add(gdstk.Reference(pkg, origin=(0, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            self._run(inp, first)
            converted = d / "first_converted.gbr"
            self.assertTrue(converted.exists())
            self.assertIn(
                "GERBERSLIM PACKAGE PROTECT 1",
                converted.read_bytes().decode("ascii"),
            )
            self._run(converted, second)
            text = second.read_bytes().decode("gbk")
            self.assertEqual(text.count("D03*"), 0)
            self.assertEqual(text.count("%AMMACRO"), 0)
            self.assertEqual(text.count("G36*"), 2)
            self.assertNotIn("GERBERSLIM", text)

    def test_near_circle_arc_path_is_not_marked_verified(self):
        from gerber_compressor.geometry import ParsedContour
        from gerber_compressor.gconsistency import verify_path_contour
        from gerber_compressor.model import Options
        from gerber_compressor.region import optimize_contour

        points = []
        for i in range(128):
            theta = i * 2 * math.pi / 128
            radius = 100000 + 450 * math.cos(3 * theta)
            points.append((
                int(round(radius * math.cos(theta))),
                int(round(radius * math.sin(theta))),
            ))
        contour = ParsedContour(points)
        kind, shape = optimize_contour(
            contour, 500.0,
            Options(
                fit_arcs=True, fit_circles=True,
                flash_circles=False, circle_flashes=False,
            ),
        )
        self.assertEqual(kind, "path")
        self.assertFalse(bool(shape.stats.get("verified", False)))
        ok, _deviation = verify_path_contour(shape, points, 500.0)
        self.assertFalse(ok)


    def test_protect_flag_is_reset_at_named_layer_boundary(self):
        from gerber_compressor.target_format import rewrite_gerber

        def rect(x, y):
            return (
                f"G36*\nG01X{x}Y{y}D02*\n"
                f"X{x + 100000}Y{y}D01*\n"
                f"X{x + 100000}Y{y + 50000}D01*\n"
                f"X{x}Y{y + 50000}D01*\nX{x}Y{y}D01*\nG37*\n"
            )

        text = (
            "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG75*\nG01*\n"
            "%LNLayerA*%\n%LPD*%\n"
            "G04 GERBERSLIM PACKAGE PROTECT 1*\n"
            + rect(0, 0)
            + "%LNLayerB*%\n%LPD*%\n"
            "G04 GERBERSLIM PACKAGE PROTECT 0*\n"
            + rect(0, 100000) + rect(200000, 100000) + rect(400000, 100000)
            + "M02*\n"
        )
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "layers.gbr"
            out = d / "out.gbr"
            inp.write_text(text, encoding="ascii")
            rewrite_gerber(str(inp), str(out), "custom")
            validate_custom_rs274x(str(out))
            result = out.read_bytes().decode("gbk")
            order, sections = _sections(result)
            self.assertEqual(order, ["LayerA", "LayerB", "玻璃MARK"])
            self.assertEqual(_flash_count(sections["LayerA"]), 0)
            self.assertEqual(_region_count(sections["LayerA"]), 1)
            self.assertEqual(_flash_count(sections["LayerB"]), 3)
            self.assertEqual(_region_count(sections["LayerB"]), 0)


    def test_macro_safe_recompression_keeps_shape_macros_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "evidence.gds"
            first = d / "first.gbr"
            second = d / "second.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1",
                package_safe=False, macro_safe=True,
            )
            CompressionEngine(str(inp), str(first), opts, detect_hardware()).run()
            converted = d / "first_converted.gbr"
            self.assertIn(
                "GERBERSLIM PACKAGE EVIDENCE 1",
                converted.read_bytes().decode("ascii"),
            )
            self._run(converted, second, package_safe=False, macro_safe=True)
            text = second.read_bytes().decode("gbk")
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("G36*"), 0)
            self.assertEqual(_macros(text)[0][1], 2)
            self.assertNotIn("GERBERSLIM", text)

    def test_unmacroizable_package_falls_back_to_whole_g36(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "bowtie.gds"
            out = d / "bowtie.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.Polygon(
                [(20, 20), (60, 60), (60, 20), (20, 60)],
                layer=1, datatype=0,
            ))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            self.assertEqual(text.count("D03*"), 0)
            self.assertEqual(text.count("%AMMACRO"), 0)
            self.assertEqual(text.count("G36*"), 6)
            self.assertNotIn("GERBERSLIM", text)


    def test_dcode_exhaustion_mixes_macro_and_whole_g36_packages(self):
        import gerber_compressor.converter as converter

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "exhaust.gds"
            out = d / "exhaust.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            a = gdstk.Cell("Package_000001")
            a.add(gdstk.rectangle((0, 0), (100, 50), layer=1, datatype=0))
            a.add(gdstk.rectangle((20, 10), (40, 30), layer=1, datatype=0))
            b = gdstk.Cell("Package_000002")
            b.add(gdstk.rectangle((0, 0), (100, 50), layer=1, datatype=0))
            b.add(gdstk.rectangle((10, 10), (30, 30), layer=1, datatype=0))
            b.add(gdstk.rectangle((60, 10), (90, 30), layer=1, datatype=0))
            c = gdstk.Cell("Package_000003")
            c.add(gdstk.rectangle((0, 0), (100, 50), layer=1, datatype=0))
            c.add(gdstk.rectangle((20, 10), (40, 30), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            top.add(gdstk.Reference(a, origin=(0, 0)))
            top.add(gdstk.Reference(b, origin=(1000, 0)))
            top.add(gdstk.Reference(c, origin=(2000, 0)))
            lib.add(a, b, c, top)
            lib.write_gds(str(inp))

            old_end = converter._PACKAGE_DCODE_END
            old_reuse = converter._PACKAGE_MACRO_MIN_REUSE
            converter._PACKAGE_DCODE_END = 11
            converter._PACKAGE_MACRO_MIN_REUSE = 2
            try:
                text = self._run(inp, out)
            finally:
                converter._PACKAGE_DCODE_END = old_end
                converter._PACKAGE_MACRO_MIN_REUSE = old_reuse
            # A and C share one macro (two flashes); B falls back to G36.
            self.assertEqual(text.count("D03*"), 2)
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("G36*"), 3)
            self.assertNotIn("GERBERSLIM", text)


    def test_identical_package_geometry_on_multiple_layers_shares_stats_safely(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "multi.gds"
            out = d / "multi.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=2, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))
            for package_safe in (True, False):
                text = self._run(
                    inp, out,
                    workers=2,
                    gds_layers="1,2",
                    gds_layer_names=((1, "L1"), (2, "L2")),
                    package_safe=package_safe,
                )
                order, sections = _sections(text)
                self.assertEqual(order, ["L1", "L2", "玻璃MARK"])
                self.assertEqual(_flash_count(sections["L1"]), 3)
                self.assertEqual(_flash_count(sections["L2"]), 3)
                self.assertEqual(_region_count(sections["L1"]), 0)
                self.assertEqual(_region_count(sections["L2"]), 0)
                d1 = {l for l in sections["L1"] if l.startswith("G54D")}
                d2 = {l for l in sections["L2"] if l.startswith("G54D")}
                self.assertTrue(d1 and d2)
                self.assertTrue(d1.isdisjoint(d2), (d1, d2))

    def test_multilayer_package_export_one_flash_per_package_per_layer(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "layers.gds"
            out = d / "layers.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((0, 100), (120, 180), layer=2, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(
                inp, out,
                workers=2,
                gds_layers="1,2",
                gds_layer_names=((1, "M1"), (2, "M2")),
            )
            order, sections = _sections(text)
            self.assertEqual(order, ["M1", "M2", "玻璃MARK"])
            self.assertEqual(_flash_count(sections["M1"]), 3)
            self.assertEqual(_flash_count(sections["M2"]), 3)
            self.assertEqual(_region_count(sections["M1"]), 0)
            self.assertEqual(_region_count(sections["M2"]), 0)
            d1 = {line for line in sections["M1"] if line.startswith("G54D")}
            d2 = {line for line in sections["M2"] if line.startswith("G54D")}
            self.assertTrue(d1 and d2)
            self.assertTrue(d1.isdisjoint(d2), (d1, d2))

    def test_top_level_mark_outside_packages_does_not_change_package_count(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "marks.gds"
            out = d / "marks.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            mark = [
                (5000 + 60 * math.cos(i * 2 * math.pi / 64),
                 5000 + 60 * math.sin(i * 2 * math.pi / 64))
                for i in range(64)
            ]
            top.add(gdstk.Polygon(mark, layer=1, datatype=0))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(inp, out)
            # Exactly one flash per package; the mark is outside any package.
            self.assertEqual(text.count("X0Y0D03*"), 1)
            self.assertEqual(text.count("X100000Y0D03*"), 1)
            self.assertEqual(text.count("X200000Y0D03*"), 1)
            self.assertIn("500000Y500000D03*", text)
            self.assertEqual(text.count("D03*"), 4)

    def test_package_count_is_stable_across_chunk_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "chunked.gds"
            out = d / "chunked.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pts = [
                (60 + 30 * math.cos(i * 2 * math.pi / 800),
                 40 + 25 * math.sin(i * 2 * math.pi / 800))
                for i in range(800)
            ]
            pkg.add(gdstk.Polygon(pts, layer=1, datatype=0))
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(40):
                top.add(gdstk.Reference(
                    pkg, origin=((i % 10) * 1000, (i // 10) * 1000)
                ))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            text = self._run(
                inp, out, workers=2, chunk_size_mb=0.05
            )
            self.assertEqual(text.count("D03*"), 40)
            self.assertEqual(text.count("G36*"), 0)
            self.assertEqual(text.count("%AMMACRO"), 1)


    def test_flattened_layout_with_package_borders_uses_all_g36_safe_mode(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "flat_border.gds"
            out = d / "flat_border.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            top = gdstk.Cell("TopCell")
            for i in range(3):
                ox = i * 1000
                top.add(gdstk.rectangle(
                    (ox, 0), (ox + 120, 80), layer=127, datatype=0
                ))
                top.add(gdstk.rectangle(
                    (ox + 10, 10), (ox + 50, 40), layer=1, datatype=0
                ))
                top.add(gdstk.rectangle(
                    (ox + 60, 10), (ox + 100, 40), layer=1, datatype=0
                ))
            lib.add(top)
            lib.write_gds(str(inp))

            logs: list[str] = []
            CompressionEngine(
                str(inp), str(out),
                Options(
                    workers=1, chunk_size_mb=1, tolerance_um=0.5,
                    output_format="custom", gds_layers="1",
                    package_safe=True,
                ),
                detect_hardware(),
                log_cb=logs.append,
            ).run()
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            self.assertEqual(text.count("D03*"), 0)
            self.assertEqual(text.count("%AMMACRO"), 0)
            self.assertEqual(text.count("G36*"), 6)
            self.assertNotIn("GERBERSLIM", text)
            joined = "\n".join(logs)
            self.assertIn("整包安全模式", joined)


    def test_default_v23_mode_uses_per_polygon_compression(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "v23.gds"
            out = d / "v23.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1",
                package_safe=False, macro_safe=False,
                package_group=False,
            )
            CompressionEngine(str(inp), str(out), opts, detect_hardware()).run()
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            # V23-compatible path: repeated individual shapes are macroized or
            # flashed independently instead of being grouped by package.
            self.assertGreater(text.count("D03*"), 3)
            self.assertGreaterEqual(text.count("G54D"), 2)
            self.assertNotIn("GERBERSLIM", text)
            macros = _macros(text)
            self.assertTrue(macros)
            self.assertTrue(all(count == 1 for _name, count in macros))


    def test_macro_safe_keeps_v23_compression_without_shape_macros(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "macro_safe.gds"
            out = d / "macro_safe.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1",
                package_safe=False, macro_safe=True,
            )
            CompressionEngine(str(inp), str(out), opts, detect_hardware()).run()
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            # Balanced mode groups repeated complete packages into one macro
            # while suppressing per-member shape macros.
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(text.count("D03*"), 3)
            self.assertEqual(text.count("G36*"), 0)
            self.assertEqual(_macros(text)[0][1], 2)


    def test_balanced_mode_groups_100_identical_packages_without_size_regression(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "many.gds"
            out = d / "many.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_0001")
            pkg.add(gdstk.rectangle((0, 0), (120, 80), layer=1, datatype=0))
            pkg.add(gdstk.rectangle((20, 20), (40, 40), layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(100):
                top.add(gdstk.Reference(pkg, origin=(i * 1000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))

            opts = Options(
                workers=1, chunk_size_mb=1, tolerance_um=0.5,
                output_format="custom", gds_layers="1",
                package_safe=False, macro_safe=True,
            )
            CompressionEngine(str(inp), str(out), opts, detect_hardware()).run()
            validate_custom_rs274x(str(out))
            text = out.read_bytes().decode("gbk")
            self.assertEqual(text.count("%AMMACRO"), 1)
            self.assertEqual(_macros(text)[0][1], 2)
            self.assertEqual(text.count("D03*"), 100)
            self.assertEqual(text.count("G36*"), 0)
            self.assertLess(out.stat().st_size, 10_000)


    def test_flattened_without_package_cells_matches_v23_exact_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "flat.gds"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            top = gdstk.Cell("TopCell")
            for i in range(3):
                ox = i * 1000
                top.add(gdstk.rectangle(
                    (ox, 0), (ox + 120, 80), layer=127, datatype=0
                ))
                top.add(gdstk.rectangle(
                    (ox + 10, 10), (ox + 50, 40), layer=1, datatype=0
                ))
                top.add(gdstk.rectangle(
                    (ox + 60, 10), (ox + 100, 40), layer=1, datatype=0
                ))
            lib.add(top)
            lib.write_gds(str(inp))
            balanced = d / "balanced.gbr"
            exact = d / "exact.gbr"
            self._run(inp, balanced, package_safe=False, macro_safe=True)
            self._run(inp, exact, package_safe=False, macro_safe=False)
            self.assertEqual(balanced.read_bytes(), exact.read_bytes())

    def test_package_macro_collinear_simplification_preserves_area(self):
        from gerber_compressor.converter import _simplify_macro_polygon

        def area2(points):
            return abs(sum(
                x1 * y2 - x2 * y1
                for (x1, y1), (x2, y2) in zip(
                    points, list(points[1:]) + [points[0]]
                )
            ))

        thin = [
            (0, 0), (1000, 0), (1000, 20),
            (20, 20), (20, 1000), (0, 1000),
        ]
        self.assertEqual(_simplify_macro_polygon(thin, 25), tuple(thin))
        self.assertEqual(area2(thin), 79200)
        notch = [
            (0, 0), (1000, 0), (1000, 4),
            (4, 4), (4, 1000), (0, 1000),
        ]
        self.assertEqual(_simplify_macro_polygon(notch, 25), tuple(notch))
        self.assertEqual(area2(notch), 15968)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "collinear.gds"
            out = d / "collinear.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            pkg = gdstk.Cell("Package_000001")
            pts = [
                (0, 0), (500, 0), (1000, 0), (1000, 500),
                (1000, 1000), (500, 1000), (0, 1000), (0, 500),
            ]
            pkg.add(gdstk.Polygon(pts, layer=1, datatype=0))
            top = gdstk.Cell("TopCell")
            for i in range(3):
                top.add(gdstk.Reference(pkg, origin=(i * 2000, 0)))
            lib.add(pkg, top)
            lib.write_gds(str(inp))
            text = self._run(
                inp, out, package_safe=True, macro_safe=True
            )
            segments = [
                int(line.split(",")[2])
                for line in text.splitlines()
                if line.startswith("4,1,")
            ]
            self.assertTrue(segments)
            self.assertEqual(min(segments), 4)

    def test_converter_warns_when_no_package_cells_exist(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inp = d / "flat.gds"
            out = d / "flat.gbr"
            lib = gdstk.Library("LIB", unit=1e-6, precision=1e-9)
            top = gdstk.Cell("TopCell")
            top.add(gdstk.rectangle((0, 0), (100, 50), layer=1, datatype=0))
            lib.add(top)
            lib.write_gds(str(inp))

            logs: list[str] = []
            CompressionEngine(
                str(inp), str(out),
                Options(
                    workers=1, chunk_size_mb=1, tolerance_um=0.5,
                    output_format="custom", gds_layers="1",
                    package_safe=True,
                ),
                detect_hardware(),
                log_cb=logs.append,
            ).run()
            validate_custom_rs274x(str(out))
            joined = "\n".join(logs)
            self.assertIn("未发现 Package_* 封装单元", joined)
            self.assertIn("结果自动建Cell", joined)


if __name__ == "__main__":
    unittest.main()
