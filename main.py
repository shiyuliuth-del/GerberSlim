from __future__ import annotations

import multiprocessing as mp
import sys


def main(argv=None) -> int:
    mp.freeze_support()
    # Headless/no-window dispatch must happen before any Qt import so that
    # unattended runs never create a QApplication or GUI window.
    from gerber_compressor.headless import maybe_run_headless

    headless_rc = maybe_run_headless(argv)
    if headless_rc is not None:
        return headless_rc
    # Import Qt only after the multiprocessing guard is installed; spawned
    # workers re-import this module and must not create a second QApplication.
    from gerber_compressor.ui import run_gui

    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
