from __future__ import annotations

import mmap
import math
import tempfile
import unittest
from pathlib import Path

from gerber_compressor.engine import iter_chunks
from gerber_compressor.fastpath import iter_fast_chunks, parse_header


class _Never:
    def is_set(self):
        return False


def make_file(path: Path, blocks: int, modal: bool = True):
    lines = ["%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*"]
    for k in range(blocks):
        cx = (k % 20) * 30000
        cy = (k // 20) * 30000
        pts = [(round(cx + 5000 * math.cos(2 * math.pi * i / 32)),
                round(cy + 5000 * math.sin(2 * math.pi * i / 32))) for i in range(32)]
        lines.append("G36*")
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D02*")
        for x, y in pts[1:]:
            lines.append(f"X{x}Y{y}D01*")
        lines.append(f"X{pts[0][0]}Y{pts[0][1]}D01*G37*")
        if modal:
            lines.append(f"X{cx - 1000}D02*")
            lines.append(f"Y{cy + 1000}D01*")
    lines.append("M02*")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


class FastPathTests(unittest.TestCase):
    def test_states_match_full_scanner(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "x.gbr"
            make_file(path, 900)
            with open(path, "rb") as f:
                data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            h = parse_header(data, len(data))
            fast = list(iter_fast_chunks(data, len(data), 64 * 1024, _Never(), h))
            slow = list(iter_chunks(data, len(data), 64 * 1024, _Never()))
            self.assertGreater(len(fast), 2)
            self.assertEqual(len(fast), len(slow))
            for a, b in zip(fast, slow):
                self.assertEqual((a.start, a.end), (b.start, b.end))
                self.assertEqual((a.initial_state.x, a.initial_state.y),
                                 (b.initial_state.x, b.initial_state.y))
                self.assertEqual(a.initial_state.interp, b.initial_state.interp)
                self.assertEqual(a.initial_state.polarity_dark, b.initial_state.polarity_dark)
                if a.index > 0:
                    self.assertEqual(a.initial_state.aperture, b.initial_state.aperture)
            data.close()

    def test_scan_modal_inherits_aperture_for_g54_and_plain_forms(self):
        """Chunk state must inherit aperture selected by G54Dnn* or Dnn*.

        Regression: the literal-prefix aperture regex used a look-behind that
        rejected G54D11* / X...Y...D11* because the preceding byte is a digit,
        leaving later chunks drawing with the wrong aperture/width.
        """
        for selector in ("G54D11*", "D11*", "X0Y0D11*"):
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "a.gbr"
                lines = [
                    "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
                    "%ADD10C,0.004*%", "%ADD11C,0.020*%", "G54D10*",
                ]
                for k in range(12):
                    lines += [
                        "G36*", f"X{k * 1000}Y0D02*",
                        f"X{k * 1000 + 100}Y0D01*",
                        f"X{k * 1000 + 100}Y100D01*",
                        f"X{k * 1000}Y100D01*",
                        f"X{k * 1000}Y0D01*", "G37*",
                    ]
                    if k == 2:
                        lines.append(selector)
                lines.append("M02*")
                path.write_text("\n".join(lines) + "\n", encoding="ascii")
                with open(path, "rb") as f:
                    data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
                h = parse_header(data, len(data))
                # Tiny chunks so at least one boundary occurs after k=2's
                # aperture selection.
                specs = list(iter_fast_chunks(data, len(data), 120, _Never(), h))
                self.assertGreater(len(specs), 3)
                inherited = [s.initial_state.aperture for s in specs[1:]]
                self.assertIn(11, inherited)
                # Once selected, D11 stays active until another selection.
                self.assertEqual(inherited[-1], 11)
                data.close()

    def test_x2_attributes_do_not_change_modal_aperture(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "attrs.gbr"
            lines = [
                "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
                "%ADD10C,0.004*%", "G54D10*",
                "%TO.C,D11*%", "%TF.FileFunction,Legend,D12*%",
            ]
            for k in range(20):
                x = k * 1000
                lines += [
                    "%TO.C,D11*%",
                    "G36*", f"X{x}Y0D02*", f"X{x + 100}Y0D01*",
                    f"X{x + 100}Y100D01*", f"X{x}Y100D01*",
                    f"X{x}Y0D01*", "G37*",
                    "%TF.FileFunction,Legend,D12*%",
                ]
            lines.append("M02*")
            path.write_text("\n".join(lines) + "\n", encoding="ascii")
            with open(path, "rb") as f:
                data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            h = parse_header(data, len(data))
            specs = list(iter_fast_chunks(data, len(data), 120, _Never(), h))
            self.assertGreater(len(specs), 2)
            for spec in specs:
                self.assertEqual(spec.initial_state.aperture, 0 if spec.index == 0 else 10)
            data.close()

    def test_chunk_state_resets_region_and_tracks_last_op(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "modal_boundary.gbr"
            lines = [
                "%FSLAX46Y46*%", "%MOMM*%", "%LPD*%", "G75*", "G01*",
                "%ADD10C,0.010*%", "G54D10*",
            ]
            for k in range(8):
                x = k * 1000
                lines += [
                    "G36*", f"X{x}Y0D02*", f"X{x + 100}Y0D01*",
                    f"X{x + 100}Y100D01*", f"X{x}Y100D01*",
                    f"X{x}Y0D01*G37*", f"X{x + 500}Y500*",
                ]
            lines.append("M02*")
            path.write_text("\n".join(lines) + "\n", encoding="ascii")
            with open(path, "rb") as f:
                data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            h = parse_header(data, len(data))
            self.assertFalse(h.region)
            specs = list(iter_fast_chunks(data, len(data), 120, _Never(), h))
            self.assertGreater(len(specs), 2)
            for spec in specs:
                self.assertFalse(spec.initial_state.region)
            self.assertTrue(any(s.initial_state.last_op == 1 for s in specs[1:]))
            data.close()

    def test_d01_run_regex_accepts_only_compact_absolute_d01(self):
        from gerber_compressor.engine import _D01_RUN_RE

        valid = [
            b"X1Y2D01*", b"G01X1Y2D01*", b"X1D01*", b"Y2D01*",
            b"X-1Y+2D1*",
        ]
        for text in valid:
            m = _D01_RUN_RE.match(text)
            self.assertIsNotNone(m, text)
            self.assertEqual(m.end(), len(text), text)
        invalid = [
            b"X1.5Y2D01*", b"X1Y2", b"X1Y2D02*", b"X1Y2D01",
            b"G02X1Y2D01*", b"G03X1Y2D01*",
        ]
        for text in invalid:
            m = _D01_RUN_RE.match(text)
            self.assertTrue(m is None or m.end() != len(text), text)


if __name__ == "__main__":
    unittest.main()
