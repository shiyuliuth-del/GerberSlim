from __future__ import annotations

import os


_GDS_MAGIC = b"\x00\x06\x00\x02"
_OAS_MAGIC = b"%SEMI-OASIS"
_GDS_SUFFIXES = {".gds", ".gds2", ".gdsii", ".oas", ".oasis"}


def is_gds_input(path: str) -> bool:
    """Return True for GDSII/OASIS input files.

    Both formats are converted to Gerber automatically before compression.
    """
    if os.path.splitext(path)[1].lower() in _GDS_SUFFIXES:
        return True
    try:
        with open(path, "rb") as f:
            head = f.read(max(len(_GDS_MAGIC), len(_OAS_MAGIC)))
        return head.startswith(_GDS_MAGIC) or head.startswith(_OAS_MAGIC)
    except OSError:
        return False
