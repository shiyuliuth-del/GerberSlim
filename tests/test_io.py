from __future__ import annotations

import unittest

from gerber_compressor.gerber_io import parse_statement
from gerber_compressor.model import GerberFormat, GraphicsState


class FormatTests(unittest.TestCase):
    def test_leading_suppression(self):
        f = GerberFormat("L", "A", 4, 6, 4, 6, True)
        self.assertEqual(f.parse_axis("123456", "x"), 123456)
        self.assertEqual(f.parse_axis("-123", "y"), -123)
        self.assertEqual(f.format_axis(123456, "x"), "123456")
        self.assertEqual(f.format_axis(-123, "y"), "-123")

    def test_trailing_suppression(self):
        f = GerberFormat("T", "A", 2, 4, 2, 4, True)
        self.assertEqual(f.parse_axis("1234", "x"), 123400)
        self.assertEqual(f.parse_axis("100000", "x"), 100000)
        self.assertEqual(f.format_axis(123400, "x"), "1234")
        self.assertEqual(f.format_axis(100000, "x"), "1")
        self.assertEqual(f.parse_axis(f.format_axis(123400, "x"), "x"), 123400)
        # A value whose encoded form has significant leading zeros (1 mm in
        # 4.6 mm format) must survive the trailing-suppression round trip.
        f46 = GerberFormat("T", "A", 4, 6, 4, 6, True)
        self.assertEqual(f46.format_axis(1_000_000, "x"), "0001")
        self.assertEqual(f46.parse_axis("0001", "x"), 1_000_000)
        self.assertEqual(f46.parse_axis(f46.format_axis(1_000_000, "x"), "x"), 1_000_000)

    def test_decimal(self):
        f = GerberFormat("D", "A", 4, 6, 4, 6, True)
        self.assertEqual(f.parse_axis("1.25", "x"), 1_250_000)
        self.assertEqual(f.format_axis(1_250_000, "x"), "1.25")


class StatementTests(unittest.TestCase):
    def setUp(self):
        self.state = GraphicsState()
        parse_statement(b"%FSLAX46Y46*%", self.state)
        parse_statement(b"%MOMM*%", self.state)
        parse_statement(b"%LPD*%", self.state)

    def test_modal_coordinates_and_region(self):
        p = parse_statement(b"G36*", self.state)
        self.assertEqual(p.g, 36)
        p = parse_statement(b"X1000Y2000D02*", self.state)
        self.assertEqual((p.x, p.y, p.d), (1000, 2000, 2))
        p = parse_statement(b"X3000D01*", self.state)
        self.assertEqual(p.x, 3000)
        self.assertIsNone(p.y)
        p = parse_statement(b"G03X5Y6I7J8D01*", self.state)
        self.assertEqual((p.g, p.x, p.i, p.j, p.d), (3, 5, 7, 8, 1))

    def test_extended_unit_and_polarity(self):
        s = GraphicsState()
        parse_statement(b"%FSLAX46Y46*%", s)
        parse_statement(b"%MOIN*%", s)
        self.assertAlmostEqual(s.unit_mm, 25.4)
        parse_statement(b"%LPC*%", s)
        self.assertFalse(s.polarity_dark)

    def test_aperture(self):
        p = parse_statement(b"D10*", self.state)
        self.assertEqual(p.d, 10)
        p = parse_statement(b"%ADD10C,0.1*%", self.state)
        self.assertEqual(p.aperture_defined, 10)


if __name__ == "__main__":
    unittest.main()
