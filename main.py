from __future__ import annotations

import multiprocessing as mp
import sys


def main() -> int:
    mp.freeze_support()
    # Import Qt only after the multiprocessing guard is installed; spawned
    # workers re-import this module and must not create a second QApplication.
    from gerber_compressor.ui import run_gui

    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
