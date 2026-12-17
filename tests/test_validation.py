from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gerber_compressor.validation import (
    GerberValidationError,
    validate_gerber_file,
)


VALID = """\
G04 header*
%FSLAX46Y46*%
%MOMM*%
%ADD10C,0.1*%
G54D10*
G01*
X0Y0D02*
X1000000Y0D01*
M02*
"""


class ValidationTests(unittest.TestCase):
    def _write(self, text: str) -> Path:
        td = tempfile.TemporaryDirectory(prefix="gerberslim-val-")
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "out.gbr"
        path.write_text(text, encoding="ascii")
        return path

    def test_valid_file_reports_gerber_x2_and_x1_compatibility(self):
        info = validate_gerber_file(str(self._write(VALID)))
        self.assertIn("Gerber X2", info.version)
        self.assertIn("RS-274X", info.version)
        self.assertIn("100% 兼容 Gerber X1", info.compatibility)
        self.assertIn("2024.05", info.spec_revision)
        self.assertIn("校验通过", info.display())
        self.assertEqual(info.x2_features, 0)

    def test_x2_attributes_are_detected_and_accepted(self):
        text = VALID.replace(
            "%ADD10C,0.1*%",
            "%TF.GenerationSoftware,GerberSlim,Test,0.4.11*%\n"
            "%TA.AperFunction,SMDPad,CuDef*%\n%ADD10C,0.1*%",
        )
        info = validate_gerber_file(str(self._write(text)))
        self.assertGreaterEqual(info.x2_features, 2)

    def test_invalid_outputs_are_rejected(self):
        cases = {
            "missing_m02": VALID.replace("M02*\n", ""),
            "undefined_aperture": VALID.replace("G54D10*", "G54D11*"),
            "nested_region": (
                "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.1*%\nG54D10*\n"
                "G36*\nX0Y0D02*\nX10Y0D01*\nG36*\nX0Y0D02*\nG37*\n"
                "G37*\nM02*\n"
            ),
            "unknown_command": VALID.replace(
                "M02*", "%ZZ123*%\nM02*"
            ),
            "unclosed_region": (
                "%FSLAX46Y46*%\n%MOMM*%\nG36*\nX0Y0D02*\nX10Y0D01*\nM02*\n"
            ),
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(GerberValidationError):
                    validate_gerber_file(str(self._write(text)))

    def test_engine_output_reports_validated_gerber_version(self):
        from gerber_compressor.engine import CompressionEngine
        from gerber_compressor.hardware import detect_hardware
        from gerber_compressor.model import Options

        td = tempfile.TemporaryDirectory(prefix="gerberslim-val-engine-")
        self.addCleanup(td.cleanup)
        d = Path(td.name)
        inp = d / "in.gbr"
        out = d / "out.gbr"
        inp.write_text(VALID, encoding="ascii")
        logs = []
        result = CompressionEngine(
            str(inp), str(out),
            Options(workers=1, chunk_size_mb=1, tolerance_um=0.5),
            detect_hardware(), log_cb=logs.append,
        ).run()
        self.assertTrue(result.gerber_version)
        self.assertIn("自定义RS-274X", result.gerber_version)
        self.assertTrue(any("Gerber 版本校验通过" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
